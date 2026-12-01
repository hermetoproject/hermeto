# SPDX-License-Identifier: GPL-3.0-only
from contextlib import nullcontext as does_not_raise
from io import BytesIO
from pathlib import Path
from typing import Literal
from unittest import mock

import pytest

from hermeto.core.checksum import ChecksumInfo, must_match_any_checksum
from hermeto.core.errors import ChecksumVerificationFailed, PackageRejected

FILE_CONTENT = "Beetlejuice! Beetlejuice! Beetlejuice!"

SHA512 = "da518fe8b800b3325fe35ca680085fe37626414d0916937a01a25ef8f5d7aa769b7233073235fce85eec717e02bb9d72062656cf2d79223792a784910c267b54"
SHA256 = "ed1f8cd69bfacf0528744b6a7084f36e8841b6128de0217503e215612a0ee835"
MD5 = "308764bc995153f7d853827a675e6731"
SHA512_SRI = "sha512-Ml8Hhh4KuIjZBgaxB0/elW/TlU3MTG5Bjb/52KqDQrVQdIFAiDK/qsjkjzRNxlDI3w+BgsAnHtn6IzqjLDKYOQ=="
SHA512_HEX = (
    "325f07861e0ab888d90606b1074fde956fd3954dcc4c6e418dbff9d8aa8342b5507481408832bfaac8e48f344"
    "dc650c8df0f8182c0271ed9fa233aa32c329839"
)

AlgorithmName = Literal["sha256", "sha512", "md5"]


def correct(algorithm: AlgorithmName) -> ChecksumInfo:
    digest = {"sha256": SHA256, "sha512": SHA512, "md5": MD5}[algorithm]
    return ChecksumInfo(algorithm, digest)


def wrong(algorithm: AlgorithmName) -> ChecksumInfo:
    hexlen = {"sha256": 64, "sha512": 128, "md5": 32}[algorithm]
    wrong_digest = "a" * hexlen
    return ChecksumInfo(algorithm, wrong_digest)


unknown = ChecksumInfo("sha0", "a" * 40)


@pytest.mark.parametrize(
    "checksums",
    [
        [correct("sha256")],
        [correct("sha512")],
        [correct("md5")],
        [correct("sha256"), correct("sha512")],
        [correct("sha512"), correct("sha256")],
        [wrong("sha256"), correct("sha256")],
        [wrong("sha512"), correct("sha256")],
        [unknown, correct("sha256")],
        # sha256 is computed first and maches the one later in the list
        [wrong("sha256"), correct("sha512"), correct("sha256")],
    ],
)
def test_verify_checksum(
    checksums: list[ChecksumInfo],
) -> None:
    filename = "spells.txt"
    path = Path("tmp/foobar") / filename
    side_effect = lambda *a, **k: BytesIO(FILE_CONTENT.encode("utf-8"))

    with does_not_raise():
        # side_effect must be used instead of return_value because some tests try to read the file
        # multiple times.
        with mock.patch("builtins.open", side_effect=side_effect):
            must_match_any_checksum(path, checksums)


@pytest.mark.parametrize(
    "checksums",
    [
        [wrong("sha256")],
        [wrong("sha512")],
        [wrong("md5")],
        [unknown],
        [wrong("sha256"), wrong("sha512"), unknown],
    ],
)
def test_verify_checksum_failure(
    checksums: list[ChecksumInfo],
) -> None:
    file = Path("tmp/foobar") / "spells.txt"
    side_effect = lambda *a, **k: BytesIO(FILE_CONTENT.encode("utf-8"))

    # side_effect must be used instead of return_value because some tests try to read the file
    # multiple times.
    with mock.patch("builtins.open", side_effect=side_effect):
        with pytest.raises(ChecksumVerificationFailed):
            must_match_any_checksum(file, checksums)


@pytest.mark.parametrize(
    "integrity, algorithm, expected",
    [
        (SHA512_SRI, "sha512", SHA512_HEX),
        (
            "sha1-ignored== sha256-ignored-too== " + SHA512_SRI,
            "sha512",
            SHA512_HEX,
        ),
        (
            "sha512 " + SHA512_SRI,
            "sha512",
            SHA512_HEX,
        ),
    ],
)
def test_convert_sri_to_hex_checksum(integrity: str, algorithm: str, expected: str) -> None:
    rv = ChecksumInfo.from_sri(integrity)
    assert rv.algorithm == algorithm
    assert rv.hexdigest == expected


@pytest.mark.parametrize(
    "integrity",
    [
        "",
        "   ",
        "sha512",
        "sha512-",
        "-noalgo",
        "sha256-",
        "sha512-not-base64",
    ],
)
def test_convert_sri_to_hex_checksum_invalid(integrity: str) -> None:
    with pytest.raises(PackageRejected):
        ChecksumInfo.from_sri(integrity)
