# SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import logging
import re
import ssl
import time
import types
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, Self, cast
from urllib.parse import urlparse

import aiofiles
import aiohttp
import aiohttp_retry
import requests
from requests import Session
from requests.adapters import HTTPAdapter
from requests.auth import AuthBase
from tenacity import RetryCallState, retry, retry_if_exception_type, wait_exponential
from tenacity.stop import stop_base
from typing_extensions import override
from urllib3.connectionpool import ConnectionPool
from urllib3.exceptions import MaxRetryError
from urllib3.response import BaseHTTPResponse
from urllib3.util.retry import Retry

from hermeto import APP_NAME, APP_VERSION
from hermeto.core.config import ProxyUrl, get_config
from hermeto.core.errors import FetchError
from hermeto.core.scm import get_repo_id
from hermeto.core.type_aliases import StrPath

_pkg_requests_session: requests.Session | None = None

SAFE_REQUEST_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
BACKOFF_FACTOR = 1.3
STATUS_FORCELIST = (429, 500, 502, 503, 504)
DEFAULT_CHUNK_SIZE = 65536  # 64KB
# Library-default User-Agents (e.g. "python-requests/2.34.2") look like scraper traffic to
# registries such as Maven Central, which then throttle or block the whole source IP, see
# https://central.sonatype.org/faq/429-tooling-provider/
USER_AGENT = f"{APP_NAME}/{APP_VERSION} (+https://github.com/hermetoproject/hermeto)"


log = logging.getLogger(__name__)


class RetryAfterJitterRetry(aiohttp_retry.JitterRetry):
    """JitterRetry that uses the Retry-After header value when present."""

    def __init__(
        self,
        max_timeout: float = 3600.0,  # 1 hour should be enough for this use case
        **kwargs: Any,
    ) -> None:
        """Initialize the RetryAfterJitterRetry.

        :param max_timeout: The maximum timeout in seconds.
        :param kwargs: Keyword arguments for the JitterRetry constructor.
        """
        kwargs["max_timeout"] = max_timeout
        super().__init__(**kwargs)

    def get_timeout(
        self,
        attempt: int,
        response: aiohttp_retry.ClientResponse | None = None,
    ) -> float:
        """Return the retry delay, preferring the Retry-After header when present."""
        default = super().get_timeout(attempt, response)

        if response is None:
            return default

        retry_after = response.headers.get("Retry-After")
        if retry_after is None:
            return default

        parsed = self._parse_retry_after(retry_after)
        if parsed is None:
            log.warning("Unparseable Retry-After header from %s: '%s'", response.url, retry_after)
            return default
        if parsed < 0:
            log.warning(
                "Retry-After resolved to negative delay (%.1fs) from %s: '%s'",
                parsed,
                response.url,
                retry_after,
            )
            return default

        return min(parsed, self._max_timeout)

    @staticmethod
    def _parse_retry_after(retry_after: str) -> float | None:
        """Parse a Retry-After header value into seconds, or None if unparseable."""
        try:
            return float(retry_after)
        except ValueError:
            pass

        try:
            parsed = parsedate_to_datetime(retry_after)
            return parsed.timestamp() - time.time()
        except ValueError:
            pass
        return None


class SyncLoggingRetry(Retry):
    """
    Retry subclass that emits a hermeto-style debug log on each retry.
    """

    def increment(
        self,
        method: str | None = None,
        url: str | None = None,
        response: BaseHTTPResponse | None = None,
        error: Exception | None = None,
        _pool: ConnectionPool | None = None,
        _stacktrace: TracebackType | None = None,
    ) -> Self:
        """
        Log retry attempt at DEBUG level.
        """
        # retry object - Named to match urllib3.Retry internal logic.
        new_retry = super().increment(
            method=method,
            url=url,
            response=response,
            error=error,
            _pool=_pool,
            _stacktrace=_stacktrace,
        )
        retry_number = len(new_retry.history)
        status = response.status if response else "N/A"
        backoff = new_retry.get_backoff_time()
        total = retry_number + cast(int, self.total) - 1
        log.debug(
            "Retrying request: retry=%d/%d url=%s status=%s backoff=%.1fs",
            retry_number,
            total,
            url,
            status,
            backoff,
        )
        return new_retry


def _get_pkg_requests_session() -> requests.Session:
    """
    A lazy initialised, module-level requests.Session with retry config.
    """
    global _pkg_requests_session
    if _pkg_requests_session is None:
        max_retries = get_config().http.max_retries
        _pkg_requests_session = Session()
        _pkg_requests_session.headers["User-Agent"] = USER_AGENT
        adapter = HTTPAdapter(
            max_retries=SyncLoggingRetry(
                backoff_factor=BACKOFF_FACTOR,
                status_forcelist=STATUS_FORCELIST,
                allowed_methods=SAFE_REQUEST_METHODS,
                total=max_retries,
                # `read` enables retries for ConnectionTimeout and ProtocolError
                # See https://github.com/urllib3/urllib3/blob/911bc94d227519483c82e516e2bf10860396afd5/src/urllib3/util/retry.py#L43
                # for details.
                read=get_config().http.max_retries,
            )
        )
        _pkg_requests_session.mount("http://", adapter)
        _pkg_requests_session.mount("https://", adapter)

    return _pkg_requests_session


# Snake case is used to match the style of tenacity.
# For further details see:
#   https://github.com/jd/tenacity/blob/32ac68f0941319c0d2f4fb927f96e4ee29bb46c6/tenacity/stop.py
class stop_after_attempt_with_attempt_number_evalutaion_deferred(stop_base):
    """A stop that lets a user set the desired number of attempts."""

    @override
    def __call__(self, retry_state: "RetryCallState") -> bool:
        return retry_state.attempt_number >= get_config().http.max_retries


def _describe_download_failure(error: BaseException) -> str:
    """
    Explain in one line why a download failed.

    >>> _describe_download_failure(requests.exceptions.SSLError("certificate has expired"))
    'SSLError: certificate has expired'
    >>> _describe_download_failure(requests.HTTPError("403 for url: https://a.com/b?sig=c"))
    'HTTPError: 403 for url: https://a.com/b?<redacted>'
    >>> _describe_download_failure(requests.HTTPError("403 for url: https://me@x:pass@a.com/b"))
    'HTTPError: 403 for url: https://<redacted>@a.com/b'
    >>> _describe_download_failure(TimeoutError())
    'TimeoutError'
    """
    name = type(error).__name__
    cause: object = error
    # When retries run out, requests wraps the urllib3 error that holds the real cause
    if error.args and isinstance(error.args[0], MaxRetryError):
        cause = error.args[0].reason or error.args[0]

    try:
        details = str(cause)
    except ValueError:
        # aiohttp fails to print some of its own errors about malformed redirect URLs
        return name

    # requests and aiohttp quote the URL they failed on in many of their errors. After a
    # redirect it can be a signed URL, so keep query strings and credentials out of the logs.
    # A malformed URL can contain any text, so nothing after the "?" is safe to keep.
    details = re.sub(r"(?<=\?).+|(?<=//)[^/?#]+(?=@)", "<redacted>", details, flags=re.DOTALL)
    return f"{name}: {details}" if details else name


def _raise_fetch_error_when_retries_exhausted(retry_state: Any) -> None:
    e = retry_state.outcome.exception()
    url = retry_state.kwargs["url"]
    raise FetchError(f"Could not download {url}: {_describe_download_failure(e)}") from e


# ChunkedEncodingError apparently happens after a connection was successfully made,
# headers were received, some data were received and the connection closed. By this
# time urllib3 appears to get past the retry mechanism that deals with ConnectionTimeout
# or ProtocolError exceptions and thus a download fails without retry. This is why
# an external retry is necessary here.
@retry(
    stop=stop_after_attempt_with_attempt_number_evalutaion_deferred(),
    wait=wait_exponential(),
    retry=retry_if_exception_type(requests.exceptions.ChunkedEncodingError),
    retry_error_callback=_raise_fetch_error_when_retries_exhausted,
)
def _download_binary_file_with_retry(
    *,
    url: str,
    download_path: StrPath,
    auth: AuthBase | None = None,
    insecure: bool = False,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> None:
    """
    Download a binary file (such as a TAR archive) from a URL.

    :param str url: URL for file download
    :param [StrPath] download_path: Path to download file to
    :param requests.auth.AuthBase auth: Authentication for the URL
    :param bool insecure: Do not verify SSL for the URL
    :param int chunk_size: Max size of each chunk to read from the response
    :raise FetchError: If download failed
    """
    config = get_config()
    timeout = (config.http.connect_timeout, config.http.read_timeout)
    log.debug("Downloading %s", url)

    session = _get_pkg_requests_session()
    try:
        response = session.get(url, stream=True, verify=not insecure, auth=auth, timeout=timeout)
        response.raise_for_status()

        with open(download_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=chunk_size):
                f.write(chunk)

    except requests.exceptions.ChunkedEncodingError:
        raise
    except requests.RequestException as e:
        raise FetchError(f"Could not download {url}: {_describe_download_failure(e)}") from e


def download_binary_file(
    url: str,
    download_path: StrPath,
    auth: AuthBase | None = None,
    insecure: bool = False,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> None:
    """A wrapper for _download_binary_file_with_retry that pins values to keywords."""
    _download_binary_file_with_retry(
        url=url,
        download_path=download_path,
        auth=auth,
        insecure=insecure,
        chunk_size=chunk_size,
    )


def _get_aiohttp_timeout() -> aiohttp.ClientTimeout:
    """Return the aiohttp timeout configuration."""
    config = get_config()
    return aiohttp.ClientTimeout(
        total=None,
        connect=config.http.connect_timeout,
        sock_read=config.http.read_timeout,
    )


# See comment to _download_binary_file(), the same applies here
# too with a correction for a different retry mechanism in use.
@retry(
    stop=stop_after_attempt_with_attempt_number_evalutaion_deferred(),
    wait=wait_exponential(),
    retry=retry_if_exception_type(aiohttp.client_exceptions.ClientPayloadError),
    retry_error_callback=_raise_fetch_error_when_retries_exhausted,
)
async def _async_download_binary_file_with_retry(
    *,
    session: aiohttp_retry.RetryClient,
    url: str,
    download_path: StrPath,
    headers: dict[str, str] | None = None,
    ssl_context: ssl.SSLContext | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> None:
    """
    Download a binary file (such as a TAR archive) from a URL using asyncio.

    :param aiohttp_retry.RetryClient session: Aiohttp interface for making HTTP requests.
    :param str url: URL for file download
    :param str download_path: File path location
    :param headers: Optional headers dict for this request.
    :param int chunk_size: Max size of each chunk to read from the response
    :raise FetchError: If download failed
    """
    timeout = _get_aiohttp_timeout()
    log.debug("Downloading %s", url)

    try:
        async with session.get(
            url,
            timeout=timeout,
            raise_for_status=True,
            ssl=ssl_context,
            headers=(headers or {}) | {"User-Agent": USER_AGENT},
        ) as response:
            async with aiofiles.open(download_path, "wb") as f:
                async for chunk in response.content.iter_chunked(chunk_size):
                    await f.write(chunk)

    except aiohttp.client_exceptions.ClientPayloadError:
        raise
    except Exception as e:
        raise FetchError(f"Could not download {url}: {_describe_download_failure(e)}") from e


async def _async_download_binary_file(
    session: aiohttp_retry.RetryClient,
    url: str,
    download_path: StrPath,
    headers: dict[str, str] | None = None,
    ssl_context: ssl.SSLContext | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> None:
    """A wrapper to _async_download_binary_file_with_retry pinning values to keywords."""
    await _async_download_binary_file_with_retry(
        session=session,
        url=url,
        download_path=download_path,
        headers=headers,
        ssl_context=ssl_context,
        chunk_size=chunk_size,
    )


def _aiohttp_create_retry_trace_config(
    retry_options: aiohttp_retry.JitterRetry,
) -> aiohttp.TraceConfig:
    """
    Creates a TraceConfig that logs retry attempts using the provided retry options.
    """

    trace_config = aiohttp.TraceConfig()

    async def on_request_end(
        _session: aiohttp.ClientSession,
        trace_config_ctx: types.SimpleNamespace,
        params: aiohttp.TraceRequestEndParams,
    ) -> None:
        attempt = trace_config_ctx.trace_request_ctx["current_attempt"]
        if attempt > 1 and params.response.status in retry_options.statuses:
            file_name = params.url.name
            log.debug(
                "Retrying request: retry=%d/%d file=%s status=%d",
                attempt - 1,
                retry_options.attempts - 1,
                file_name,
                params.response.status,
            )

    async def on_request_exception(
        _session: aiohttp.ClientSession,
        trace_config_ctx: types.SimpleNamespace,
        params: aiohttp.TraceRequestExceptionParams,
    ) -> None:
        attempt = trace_config_ctx.trace_request_ctx["current_attempt"]
        exception_valid = any(isinstance(params.exception, exc) for exc in retry_options.exceptions)
        if attempt > 1 and exception_valid:
            file_name = params.url.name
            log.debug(
                "Retrying request: retry=%d/%d file=%s exception=%s",
                attempt - 1,
                retry_options.attempts - 1,
                file_name,
                type(params.exception).__name__,
            )

    trace_config.on_request_exception.append(on_request_exception)
    trace_config.on_request_end.append(on_request_end)
    return trace_config


async def async_download_files(
    files_to_download: Mapping[str, StrPath],
    concurrency_limit: int,
    ssl_context: ssl.SSLContext | None = None,
    headers: Mapping[str, dict[str, str]] | None = None,
) -> None:
    """Asynchronous function to download files.

    :param files_to_download: Mapping of URLs to file paths to download.
    :param concurrency_limit: Max number of concurrent tasks (downloads).
    :param ssl_context: Optional SSL context for the requests.
    :param headers: Optional per-URL headers mapping (URL -> headers dict).
    """

    max_retries = get_config().http.max_retries
    # aiohttp uses n calls (1 call, n-1 retries).
    max_retries = max_retries + 1
    retry_options = RetryAfterJitterRetry(
        start_timeout=BACKOFF_FACTOR,
        attempts=max_retries,
        statuses=set(STATUS_FORCELIST),
        exceptions={
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
        },
    )

    retry_client = aiohttp_retry.RetryClient(
        retry_options=retry_options,
        trace_configs=[_aiohttp_create_retry_trace_config(retry_options)],
        # respect proxy settings and .netrc
        trust_env=True,
        # preserve percent-encoding in redirect URLs (e.g. signed CloudFront URLs)
        requote_redirect_url=False,
        headers={"User-Agent": USER_AGENT},
    )

    async with retry_client as session:
        tasks: set[asyncio.Task] = set()

        for url, download_path in files_to_download.items():
            if len(tasks) >= concurrency_limit:
                # Wait for some download to finish before adding a new one
                done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                # Check for exceptions
                try:
                    await asyncio.gather(*done)
                except FetchError:
                    # Close retry_client if any request fails (other tasks can be running,
                    # if a task is closed with the client open, an Warning is raised).
                    await retry_client.close()
                    for t in tasks:
                        t.cancel()
                    raise

            tasks.add(
                asyncio.create_task(
                    _async_download_binary_file(
                        session,
                        url,
                        download_path,
                        ssl_context=ssl_context,
                        headers=headers.get(url) if headers else None,
                    )
                )
            )

        await asyncio.gather(*tasks)


def get_vcs_qualifiers(path_root: StrPath) -> dict[str, str]:
    """Return vcs_url qualifiers dict for the git repository at path_root.

    :param path_root: Root path of the git repository
    :return: Dictionary containing vcs_url qualifier
    """
    repo_id = get_repo_id(path_root)
    vcs_url = repo_id.as_vcs_url_qualifier()
    return {"vcs_url": vcs_url}


def extract_git_info(vcs_url: str) -> dict[str, Any]:
    """
    Extract important info from a VCS requirement URL.

    Given a URL such as git+https://user:pass@host:port/namespace/repo.git@123456?foo=bar#egg=spam
    this function will extract:
    - the "clean" URL: https://user:pass@host:port/namespace/repo.git
    - the git ref: 123456
    - the host, namespace and repo: host:port, namespace, repo

    The clean URL and ref can be passed straight to scm.Git to fetch the repo.
    The host, namespace and repo will be used to construct the file path under deps/pip.

    :param str vcs_url: The URL of a VCS requirement, must be valid (have git ref in path)
    :return: Dict with url, ref, host, namespace and repo keys
    """
    # If scheme is git+protocol://, keep only protocol://
    # Do this before parsing URL, otherwise urllib may not extract URL params
    if vcs_url.startswith("git+"):
        vcs_url = vcs_url[len("git+") :]

    url = urlparse(vcs_url)

    ref = url.path[-40:]  # Take the last 40 characters (the git ref)
    clean_path = url.path[:-41]  # Drop the last 41 characters ('@' + git ref)

    # Note: despite starting with an underscore, the namedtuple._replace() method is public
    clean_url = url._replace(path=clean_path, params="", query="", fragment="")

    # Assume everything up to the last '@' is user:pass. This should be kept in the
    # clean URL used for fetching, but should not be considered part of the host.
    _, _, clean_netloc = url.netloc.rpartition("@")

    namespace_repo = clean_path.strip("/")
    if namespace_repo.endswith(".git"):
        namespace_repo = namespace_repo[: -len(".git")]

    # Everything up to the last '/' is namespace, the rest is repo
    namespace, _, repo = namespace_repo.rpartition("/")

    return {
        "url": clean_url.geturl(),
        "ref": ref.lower(),
        "host": clean_netloc,
        "namespace": namespace,
        "repo": repo,
    }


def patch_url_to_point_to_proxy(url: str, proxy_url: ProxyUrl) -> str:
    """
    >>> patch_url_to_point_to_proxy('https://registry.npmjs.org/foo/-/foo-1.0.0.tgz', 'http://proxy.com/npm/registry')
    'http://proxy.com/npm/registry/foo/-/foo-1.0.0.tgz'
    >>> patch_url_to_point_to_proxy('https://registry.npmjs.org/foo/-/foo-1.0.0.tgz', 'http://proxy.com/npm/registry/')
    'http://proxy.com/npm/registry/foo/-/foo-1.0.0.tgz'
    >>> patch_url_to_point_to_proxy('https://rubygems.org/downloads/foo-1.0.0.gem', 'http://proxy.com/rubygems/registry/')
    'http://proxy.com/rubygems/registry/downloads/foo-1.0.0.gem'
    """
    str_proxy_url = str(proxy_url)
    str_proxy_url = str_proxy_url if str_proxy_url[-1] == "/" else str_proxy_url + "/"
    url_path = urlparse(url).path.removeprefix("/")
    return str_proxy_url + url_path
