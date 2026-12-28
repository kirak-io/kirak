# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/storage/processors/file_validator.py."""
import pytest

from kirak.storage.processors.file_validator import (
    parse_size_string,
    validate_file,
    validate_image,
)


# The validator checks the file's leading bytes against its extension, so test files carry a real header.
_HEADERS = {
    "jpg": bytes.fromhex("ffd8ffe0"),
    "jpeg": bytes.fromhex("ffd8ffe0"),
    "png": bytes.fromhex("89504e470d0a1a0a"),
    "gif": b"GIF89a",
    "webp": b"RIFF" + bytes(4) + b"WEBP",
    "pdf": b"%PDF-1.4",
    "zip": b"PK" + bytes.fromhex("0304"),
    "docx": b"PK" + bytes.fromhex("0304"),
}


def _content(ext, size=100):
    header = _HEADERS.get(ext, b"")
    return header + b"x" * (size - len(header))


class MockConfig:
    image_allowed_types = "jpg,jpeg,png,webp,gif"
    image_max_size = "5mb"
    file_allowed_types = "pdf,doc,docx,xls,xlsx,csv,txt,zip"
    file_max_size = "50mb"


@pytest.fixture()
def cfg():
    return MockConfig()


class TestParseSizeString:
    def test_megabytes(self):
        assert parse_size_string("5mb") == 5 * 1024 ** 2

    def test_kilobytes(self):
        assert parse_size_string("100kb") == 100 * 1024

    def test_gigabytes(self):
        assert parse_size_string("2gb") == 2 * 1024 ** 3

    def test_bytes(self):
        assert parse_size_string("512b") == 512

    def test_bare_integer(self):
        assert parse_size_string("1024") == 1024

    def test_decimal_megabytes(self):
        assert parse_size_string("0.5mb") == int(0.5 * 1024 ** 2)

    def test_case_insensitive(self):
        assert parse_size_string("5MB") == parse_size_string("5mb")


class TestValidateImage:
    def _bytes(self, size=100):
        return b"x" * size

    def test_allowed_jpg_passes(self, cfg):
        ok, msg = validate_image(_content("jpg"), "photo.jpg", cfg)
        assert ok is True
        assert msg == ""

    def test_allowed_png_passes(self, cfg):
        ok, msg = validate_image(_content("png"), "logo.png", cfg)
        assert ok is True

    def test_allowed_webp_passes(self, cfg):
        ok, msg = validate_image(_content("webp"), "hero.webp", cfg)
        assert ok is True

    def test_blocked_extension_fails(self, cfg):
        ok, msg = validate_image(_content("exe"), "script.exe", cfg)
        assert ok is False
        assert ".exe" in msg

    def test_svg_blocked_by_default_config(self):
        # Default MockConfig does not include svg
        ok, msg = validate_image(b"<svg/>", "icon.svg", MockConfig())
        assert ok is False

    def test_size_within_limit_passes(self, cfg):
        ok, _ = validate_image(_content("jpg", 4 * 1024 ** 2), "img.jpg", cfg)  # 4 MB
        assert ok is True

    def test_size_over_limit_fails(self, cfg):
        ok, msg = validate_image(_content("jpg", 6 * 1024 ** 2), "img.jpg", cfg)  # 6 MB
        assert ok is False
        assert "exceeds" in msg

    def test_no_extension_fails(self, cfg):
        ok, msg = validate_image(self._bytes(), "noextension", cfg)
        assert ok is False

    def test_jpeg_alias_accepted(self, cfg):
        ok, _ = validate_image(_content("jpeg"), "photo.jpeg", cfg)
        assert ok is True


class TestValidateFile:
    def _bytes(self, size=100):
        return b"x" * size

    def test_allowed_pdf_passes(self, cfg):
        ok, msg = validate_file(_content("pdf"), "report.pdf", cfg)
        assert ok is True
        assert msg == ""

    def test_allowed_docx_passes(self, cfg):
        ok, _ = validate_file(_content("docx"), "doc.docx", cfg)
        assert ok is True

    def test_allowed_zip_passes(self, cfg):
        ok, _ = validate_file(_content("zip"), "archive.zip", cfg)
        assert ok is True

    def test_blocked_extension_fails(self, cfg):
        ok, msg = validate_file(_content("exe"), "malware.exe", cfg)
        assert ok is False
        assert ".exe" in msg

    def test_size_within_limit_passes(self, cfg):
        ok, _ = validate_file(_content("pdf", 10 * 1024 ** 2), "large.pdf", cfg)  # 10 MB
        assert ok is True

    def test_size_over_limit_fails(self, cfg):
        ok, msg = validate_file(_content("pdf", 60 * 1024 ** 2), "huge.pdf", cfg)  # 60 MB
        assert ok is False
        assert "exceeds" in msg

    def test_no_extension_fails(self, cfg):
        ok, msg = validate_file(self._bytes(), "noext", cfg)
        assert ok is False


class TestSvgNotAnImageType:
    def test_default_image_types_exclude_svg(self):
        from kirak.core.manifest import StorageManifest
        assert "svg" not in StorageManifest().image_allowed_types.split(",")

    def test_svg_opted_in_is_still_refused_with_a_clear_message(self):
        cfg = MockConfig()
        cfg.image_allowed_types = "jpg,svg"
        ok, msg = validate_image(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "icon.svg", cfg)
        assert ok is False
        assert "upload_file" in msg
