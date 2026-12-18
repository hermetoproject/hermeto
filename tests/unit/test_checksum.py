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
# SHA512_SRI and SHA512_HEX are unrelated to constants above.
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
        pytest.param([correct("sha256")], id="correct_sha256"),
        pytest.param([correct("sha512")], id="correct_sha512"),
        pytest.param([correct("md5")], id="correct_md5"),
        pytest.param(
            [correct("sha256"), correct("sha512")],
            id="choice_can_be_made_from_several_correct_hashes",
        ),
        pytest.param(
            [wrong("sha256"), correct("sha256")],
            id="choice_can_be_made_between_an_incorrect_and_correct_hash_for_same_algorithm",
        ),
        pytest.param(
            [wrong("sha512"), correct("sha256")],
            id="choice_can_be_made_when_incorrect_hash_is_present_among_correct_ones",
        ),
        pytest.param(
            [unknown, correct("sha256")],
            id="choice_can_be_made_when_unknown_hash_is_present_among_correct_ones",
        ),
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
        pytest.param([wrong("sha256")], id="wrong_sha256"),
        pytest.param([wrong("sha512")], id="wrong_sha512"),
        pytest.param([wrong("md5")], id="wrong_md5"),
        pytest.param([unknown], id="unknown_algorithm"),
        pytest.param([wrong("sha256"), wrong("sha512"), unknown], id="multiple_wrong_checksums"),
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
        pytest.param(SHA512_SRI, "sha512", SHA512_HEX, id="to_sha512"),
        pytest.param(
            "sha1-ignored== sha256-ignored-too== " + SHA512_SRI,
            "sha512",
            SHA512_HEX,
            id="ignores_wrong_prefixes",
        ),
        pytest.param("sha512 " + SHA512_SRI, "sha512", SHA512_HEX, id="ignores_correct_prefix"),
    ],
)
def test_convert_sri_to_hex_checksum(integrity: str, algorithm: str, expected: str) -> None:
    rv = ChecksumInfo.from_sri(integrity)
    assert rv.algorithm == algorithm
    assert rv.hexdigest == expected


@pytest.mark.parametrize(
    "integrity",
    [
        pytest.param("", id="empty_sri_string"),
        pytest.param("   ", id="whitespaces_only_sri_string"),
        pytest.param("sha512", id="just_prefix_sha512"),
        pytest.param("sha512-", id="just_prefix_sha512_and_dash"),
        pytest.param("-noalgo", id="missing_algorithm"),
        pytest.param("sha256-", id="just_prefix_sha256_and_dash"),
        pytest.param("sha512-not-base64", id="wrong_hash_format"),
    ],
)
def test_convert_sri_to_hex_checksum_invalid(integrity: str) -> None:
    with pytest.raises(PackageRejected):
        ChecksumInfo.from_sri(integrity)
