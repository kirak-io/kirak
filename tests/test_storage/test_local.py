"""Tests for kirak/storage/services/local.py -- path traversal and basic upload."""
import os
import tempfile
from pathlib import Path

import pytest
from fastapi import HTTPException

from kirak.storage.services.local import LocalProvider


@pytest.fixture()
def tmp_upload_dir(tmp_path: Path) -> Path:
    return tmp_path / "uploads"


@pytest.fixture()
def provider(tmp_upload_dir: Path) -> LocalProvider:
    return LocalProvider(config={"upload_dir": str(tmp_upload_dir), "visibility": "public"})


class TestPathTraversalPrevention:
    def test_traversal_with_dotdot_raises_400(self, provider):
        with pytest.raises(HTTPException) as exc_info:
            provider._full_path("../etc/passwd")
        assert exc_info.value.status_code == 400

    def test_absolute_path_treated_as_relative(self, provider, tmp_upload_dir):
        # Leading slash is stripped by lstrip("/") so /etc/passwd becomes etc/passwd,
        # which resolves inside the upload dir -- it is NOT a traversal.
        result = provider._full_path("/etc/passwd")
        assert str(result).startswith(str(tmp_upload_dir.resolve()))

    def test_double_dotdot_raises_400(self, provider):
        with pytest.raises(HTTPException):
            provider._full_path("../../etc/shadow")

    def test_encoded_traversal_raises_400(self, provider):
        # URL-decoded traversal attempt
        with pytest.raises(HTTPException):
            provider._full_path("images/../../../../etc/passwd")

    def test_valid_nested_path_is_allowed(self, provider, tmp_upload_dir):
        result = provider._full_path("images/avatar.jpg")
        assert str(result).startswith(str(tmp_upload_dir.resolve()))

    def test_valid_root_file_is_allowed(self, provider, tmp_upload_dir):
        result = provider._full_path("photo.png")
        assert str(result).startswith(str(tmp_upload_dir.resolve()))


class TestPublicUrl:
    def test_returns_media_prefix(self, provider):
        url = provider._public_url("images/avatar.jpg")
        assert url == "/media/local/images/avatar.jpg"

    def test_strips_leading_slash(self, provider):
        url = provider._public_url("/images/avatar.jpg")
        assert url == "/media/local/images/avatar.jpg"


class TestUpload:
    async def test_upload_creates_file(self, provider, tmp_upload_dir):
        content = b"hello world"
        url = await provider.upload(content, "test.txt", "text/plain")
        expected_path = tmp_upload_dir / "test.txt"
        assert expected_path.exists()
        assert expected_path.read_bytes() == content
        assert url == "/media/local/test.txt"

    async def test_upload_creates_parent_directories(self, provider, tmp_upload_dir):
        await provider.upload(b"img", "nested/dir/photo.jpg", "image/jpeg")
        assert (tmp_upload_dir / "nested" / "dir" / "photo.jpg").exists()

    async def test_delete_removes_file(self, provider, tmp_upload_dir):
        await provider.upload(b"data", "to_delete.txt")
        assert (tmp_upload_dir / "to_delete.txt").exists()
        deleted = await provider.delete("to_delete.txt")
        assert deleted is True
        assert not (tmp_upload_dir / "to_delete.txt").exists()

    async def test_deleting_a_missing_file_succeeds_as_on_every_provider(self, provider):
        assert await provider.delete("does_not_exist.txt") is True


class TestListWithUnresolvedUploadDir:
    """upload_dir is usually relative ("assets/media") or behind a symlink; list must still work."""

    async def test_relative_upload_dir(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        provider = LocalProvider({"name": "local", "upload_dir": "media", "visibility": "public"})
        await provider.upload(b"x", "docs/a.txt")
        files = await provider.list_files("")
        assert [f["path"] for f in files] == ["docs/a.txt"]
        assert files[0]["url"] == "/media/local/docs/a.txt"

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
    async def test_upload_dir_behind_a_symlink(self, tmp_path):
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real")
        provider = LocalProvider({"name": "local", "upload_dir": str(tmp_path / "link"),
                                  "visibility": "public"})
        await provider.upload(b"x", "docs/a.txt")
        assert [f["path"] for f in await provider.list_files("docs/")] == ["docs/a.txt"]


class TestPrivateIsDefault:
    """A local instance is private unless it opts into public: get_url signs, the serve
    route checks the signature. The default must be secure."""

    @pytest.fixture()
    def signing_key(self, monkeypatch):
        monkeypatch.setenv("KIRAK_STORAGE_URL_SIGNING_KEY", "test-signing-key")

    @pytest.fixture()
    def private(self, tmp_upload_dir, signing_key) -> LocalProvider:
        return LocalProvider(config={"name": "local", "upload_dir": str(tmp_upload_dir)})

    def test_defaults_to_private(self, tmp_upload_dir):
        assert LocalProvider(config={"upload_dir": str(tmp_upload_dir)}).is_private is True

    async def test_upload_returns_a_signed_url(self, private):
        url = await private.upload(b"data", "docs/a.txt")
        assert url.startswith("/media/local/docs/a.txt?")
        assert "exp=" in url and "sig=" in url

    async def test_get_url_is_signed_and_list_urls_are_signed(self, private):
        await private.upload(b"data", "docs/a.txt")
        assert "sig=" in (await private.get_url("docs/a.txt"))
        assert "sig=" in (await private.list_files(""))[0]["url"]

    async def test_mount_without_a_signing_key_fails(self, tmp_upload_dir, monkeypatch):
        from fastapi import FastAPI

        from kirak.core.exceptions import ConfigurationError

        monkeypatch.delenv("KIRAK_STORAGE_URL_SIGNING_KEY", raising=False)
        monkeypatch.delenv("KIRAK_AUTH_JWT_SECRET_KEY", raising=False)
        provider = LocalProvider(config={"name": "local", "upload_dir": str(tmp_upload_dir)})
        with pytest.raises(ConfigurationError, match="signing key"):
            provider.after_mount(FastAPI())

    async def test_served_only_with_a_valid_signature(self, private, tmp_upload_dir, signing_key):
        from urllib.parse import urlsplit

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        url = await private.upload(b"secret bytes", "docs/a.txt")
        app = FastAPI()
        private.after_mount(app)
        client = TestClient(app)

        signed = urlsplit(url)
        assert client.get(f"{signed.path}?{signed.query}").content == b"secret bytes"
        # No signature, tampered path, and tampered signature are all refused.
        assert client.get(signed.path).status_code == 403
        assert client.get(f"/media/local/docs/other.txt?{signed.query}").status_code == 403
        assert client.get(f"{signed.path}?{signed.query}X").status_code == 403

    async def test_expired_signature_is_refused(self, private, tmp_upload_dir, signing_key):
        from urllib.parse import parse_qs, urlsplit

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        await private.upload(b"x", "docs/a.txt")
        url = private._url_for("docs/a.txt", expires=-10)  # already expired
        app = FastAPI()
        private.after_mount(app)
        signed = urlsplit(url)
        assert parse_qs(signed.query)["exp"][0]  # carries an expiry
        assert TestClient(app).get(f"{signed.path}?{signed.query}").status_code == 403
