# SPDX-License-Identifier: GPL-3.0-only
import base64
import hashlib
import zipfile

import pytest

from hermeto.core.errors import PackageRejected
from hermeto.core.package_managers.nuget.content_hash import content_hash
from hermeto.core.rooted_path import RootedPath


@pytest.fixture
def unsigned_package(rooted_tmp_path: RootedPath) -> RootedPath:
    package = rooted_tmp_path.join_within_root("package.nupkg")

    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("Package.nuspec", "<package />")
        archive.writestr("lib/net8.0/Package.dll", b"binary")

    return package


def _sha512_base64(package: RootedPath) -> str:
    return base64.b64encode(hashlib.sha512(package.path.read_bytes()).digest()).decode()


def test_unsigned_package(unsigned_package: RootedPath) -> None:
    assert content_hash(unsigned_package) == _sha512_base64(unsigned_package)


def test_signed_package(unsigned_package: RootedPath) -> None:
    unsigned_hash = _sha512_base64(unsigned_package)

    # Signing appends the signature file the same way as zipfile does
    with zipfile.ZipFile(unsigned_package, "a") as archive:
        archive.writestr(".signature.p7s", b"signature")

    assert content_hash(unsigned_package) == unsigned_hash


def test_not_a_zip_archive(rooted_tmp_path: RootedPath) -> None:
    package = rooted_tmp_path.join_within_root("package.nupkg")
    package.path.write_bytes(b"<html>Not Found</html>")

    with pytest.raises(PackageRejected):
        content_hash(package)
