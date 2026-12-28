"""A stored path must name the uploaded file's type, and every file the local
provider serves is sandboxed; only images and PDFs are shown inline (2026-11-25)."""
import io
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from kirak.core.exceptions import ValidationError
from kirak.core.manifest import StorageManifest
from kirak.storage.operations.upload_file import _upload_file
from kirak.storage.operations.upload_image import _upload_image
from kirak.storage.services.local import LocalProvider
from kirak.storage.storage import Storage

from .conftest import SYSTEM_USER

PDF = b"%PDF-1.4\n% test document\n"


def _storage(tmp_path):
    providers = {"main": {"type": "local", "upload_dir": str(tmp_path / "main"), "visibility": "public"}}
    manifest = StorageManifest(default_provider="main", providers=providers)
    return Storage(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(storage=manifest)))


async def _upload(storage, path, filename, data=PDF):
    params = {"file": data, "path": path, "filename": filename}
    return await _upload_file(storage, "storage", params, SYSTEM_USER)


class TestStoredPathNamesTheFileType:
    async def test_a_path_with_another_extension_is_refused(self, tmp_path):
        with pytest.raises(ValidationError):
            await _upload(_storage(tmp_path), "docs/report.html", "report.pdf")
        assert not (tmp_path / "main").exists()

    async def test_a_path_without_an_extension_takes_the_filenames(self, tmp_path):
        result = await _upload(_storage(tmp_path), "docs/report", "report.pdf")
        assert result["data"]["path"] == "docs/report.pdf"
        assert (tmp_path / "main" / "docs" / "report.pdf").is_file()

    async def test_a_dot_in_a_directory_name_is_not_an_extension(self, tmp_path):
        result = await _upload(_storage(tmp_path), "reports.v2/report", "report.pdf")
        assert result["data"]["path"] == "reports.v2/report.pdf"

    async def test_the_extension_match_ignores_case(self, tmp_path):
        result = await _upload(_storage(tmp_path), "docs/report.PDF", "report.pdf")
        assert result["data"]["path"] == "docs/report.PDF"

    async def test_a_path_that_names_no_file_is_refused(self, tmp_path):
        with pytest.raises(ValidationError):
            await _upload(_storage(tmp_path), "docs/", "report.pdf")

    async def test_an_image_path_with_another_extension_is_refused(self, tmp_path):
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, format="PNG")
        params = {"file": buffer.getvalue(), "path": "img/pic.html", "filename": "pic.png"}
        with pytest.raises(ValidationError):
            await _upload_image(_storage(tmp_path), "storage", params, SYSTEM_USER)
        assert not (tmp_path / "main").exists()


SERVED = [
    ("docs/page.html", False),
    ("docs/vector.svg", False),
    ("docs/notes.txt", False),
    ("docs/report.pdf", True),
    ("docs/pic.png", True),
]


def _assert_served_safely(response, inline):
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == "sandbox"
    disposition = response.headers.get("content-disposition", "")
    assert disposition.startswith("attachment") is (not inline)


@pytest.fixture()
def signing_key(monkeypatch):
    monkeypatch.setenv("KIRAK_STORAGE_URL_SIGNING_KEY", "test-signing-key")


class TestServedFiles:
    @pytest.mark.parametrize("name, inline", SERVED)
    async def test_a_public_mount_sandboxes_every_file(self, tmp_path, name, inline):
        provider = LocalProvider(config={"upload_dir": str(tmp_path / "up"), "visibility": "public"})
        app = FastAPI()
        provider.after_mount(app)
        await provider.upload(b"bytes", name)
        response = TestClient(app).get(f"{provider.url_prefix}/{name}")
        _assert_served_safely(response, inline)

    @pytest.mark.parametrize("name, inline", SERVED)
    async def test_a_signed_route_sandboxes_every_file(self, tmp_path, signing_key, name, inline):
        from urllib.parse import urlsplit

        provider = LocalProvider(config={"upload_dir": str(tmp_path / "up")})
        app = FastAPI()
        provider.after_mount(app)
        signed = urlsplit(await provider.upload(b"bytes", name))
        response = TestClient(app).get(f"{signed.path}?{signed.query}")
        _assert_served_safely(response, inline)
