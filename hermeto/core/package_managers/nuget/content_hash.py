# SPDX-License-Identifier: GPL-3.0-only
"""
Compute the contentHash that NuGet writes into packages.lock.json.

It is the SHA-512 of the package before it was signed. Signing appends a file to the ZIP archive:

    unsigned: [file entries] [central directory] [EOCD]
    signed:   [file entries] [signature file entry] [central directory] [signature CDFH] [EOCD]
"""

# NuGet's implementation is GetPackageContentHash in
# https://github.com/NuGet/NuGet.Client/blob/7a84dac70389380433c19c244f6c26fc2df55688/src/NuGet.Core/NuGet.Packaging/Signing/Archive/SignedPackageArchiveUtility.cs#L564
# ZIP format and terminology: https://en.wikipedia.org/wiki/ZIP_(file_format)#Structure

import base64
import hashlib
import struct
import zipfile
from typing import NamedTuple

from typing_extensions import Buffer

from hermeto.core.errors import PackageRejected
from hermeto.core.rooted_path import RootedPath

SIGNATURE_FILE_NAME = ".signature.p7s"

# Every end of central directory record (EOCD) starts with these bytes
EOCD_MAGIC_NUMBER = b"PK\x05\x06"
EOCD = struct.Struct(
    "<"  # Little-endian, no padding
    "4s"  # EOCD_MAGIC_NUMBER
    "4H"  # Disk numbers and record counts, 2 bytes each
    "2L"  # Central directory size and offset, 4 bytes each
    "H"  # Comment length, 2 bytes
)

# Central directory file header size without the file name, extra field and comment
CDFH_FIXED_SIZE = 46


class _EndOfCentralDirectoryRecord(NamedTuple):
    """The record at the end of a ZIP archive that says where its central directory is."""

    magic_number: bytes
    number_of_this_disk: int
    disk_where_central_directory_starts: int
    central_directory_records_on_this_disk: int
    total_central_directory_records: int
    central_directory_size: int
    central_directory_offset: int
    comment_length: int


def content_hash(package_path: RootedPath) -> str:
    """Return the NuGet content hash of the .nupkg at package_path."""
    package = package_path.path.read_bytes()

    signature = _find_signature(package_path)
    parts = [package] if signature is None else _remove_signature(package, signature)

    sha512 = hashlib.sha512()
    for part in parts:
        sha512.update(part)

    return base64.b64encode(sha512.digest()).decode()


def _find_signature(package_path: RootedPath) -> zipfile.ZipInfo | None:
    try:
        with zipfile.ZipFile(package_path) as archive:
            files = archive.infolist()
    except zipfile.BadZipFile as e:
        raise PackageRejected(
            f"Package {package_path.path.name} is not a valid ZIP archive",
            solution="The download may have been corrupted, please try again.",
        ) from e

    # NuGet appends the signature as the last file, other layouts are not supported
    if files and files[-1].filename == SIGNATURE_FILE_NAME:
        return files[-1]

    return None


def _remove_signature(package: bytes, signature: zipfile.ZipInfo) -> list[Buffer]:
    """
    Return the package as it was before it was signed.

    Cut out the signature from the file entries and the central directory, and change the end
    of central directory record to reflect that.

    :param package: content of the signed package
    :param signature: the signature file, which must be the last file in the package
    :return: parts of the unsigned package, not joined to avoid copying large packages
    """
    view = memoryview(package)

    eocd_offset = package.rfind(EOCD_MAGIC_NUMBER)
    eocd = _EndOfCentralDirectoryRecord._make(EOCD.unpack_from(package, eocd_offset))

    # Cut out signature from file entries
    file_entries = view[: signature.header_offset]

    # Cut out signature from central directory
    # Signed packages are never ZIP64
    # https://github.com/NuGet/NuGet.Client/blob/7a84dac70389380433c19c244f6c26fc2df55688/src/NuGet.Core/NuGet.Packaging/Signing/Utility/SigningUtility.cs#L192-L194
    signature_cdfh_offset = eocd_offset - _central_directory_file_header_size(signature)
    central_directory = view[eocd.central_directory_offset : signature_cdfh_offset]

    # Change end of central directory record to reflect the removed signature
    unsigned_eocd = eocd._replace(
        central_directory_records_on_this_disk=eocd.central_directory_records_on_this_disk - 1,
        total_central_directory_records=eocd.total_central_directory_records - 1,
        central_directory_size=len(central_directory),
        central_directory_offset=len(file_entries),
    )

    comment = package[eocd_offset + EOCD.size :]

    return [file_entries, central_directory, EOCD.pack(*unsigned_eocd), comment]


def _central_directory_file_header_size(file: zipfile.ZipInfo) -> int:
    return CDFH_FIXED_SIZE + len(file.orig_filename) + len(file.extra) + len(file.comment)
