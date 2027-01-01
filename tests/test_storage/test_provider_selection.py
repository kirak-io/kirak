# SPDX-License-Identifier: Apache-2.0
"""Named provider instances in the Storage module: selection, allow-list, routes, mounts."""

import contextlib
import io
import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from PIL import Image

from kirak.core.error_response import create_error_response
from kirak.core.exceptions import ConfigurationError, KirakException, ValidationError
from kirak.core.manifest import StorageManifest
from kirak.storage.operations.upload_file import _upload_file
from kirak.storage.operations.upload_image import _upload_image
from kirak.storage.providers.base import StorageProvider
from kirak.storage.router import get_router
from kirak.storage.storage import Storage

from .conftest import SYSTEM_USER


def _storage(providers, default="main", **manifest_fields):
    manifest = StorageManifest(default_provider=default, providers=providers, **manifest_fields)
    instance = SimpleNamespace(manifest=SimpleNamespace(storage=manifest))
    return Storage(kirak_instance=instance)


def _two_local(tmp_path, visibility="public", **manifest_fields):
    # Public by default here so these selection/URL tests assert plain /media URLs;
    # visibility itself is covered by TestVisibility and tests/test_storage/test_local.py.
    providers = {
        "main": {"type": "local", "upload_dir": str(tmp_path / "main"), "visibility": visibility},
        "archive": {"type": "local", "upload_dir": str(tmp_path / "archive"), "visibility": visibility},
    }
    return _storage(providers, **manifest_fields)


def _png_bytes(size=(40, 40)):
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


async def _upload(storage, path="files/a.txt", provider=None):
    params = {"file": b"hello", "filename": "a.txt", "path": path}
    if provider is not None:
        params["provider"] = provider
    return await _upload_file(storage, "storage", params, SYSTEM_USER)


class TestUploadSelection:
    async def test_default_provider_used_when_none_given(self, tmp_path):
        result = await _upload(_two_local(tmp_path))
        assert result["data"]["provider"] == "main"
        assert result["data"]["url"] == "/media/main/files/a.txt"
        assert (tmp_path / "main" / "files" / "a.txt").read_bytes() == b"hello"
        assert not (tmp_path / "archive").exists()

    async def test_provider_param_selects_another_instance(self, tmp_path):
        result = await _upload(_two_local(tmp_path), provider="archive")
        assert result["data"]["provider"] == "archive"
        assert result["data"]["url"] == "/media/archive/files/a.txt"
        assert (tmp_path / "archive" / "files" / "a.txt").exists()
        assert not (tmp_path / "main").exists()

    async def test_unlisted_provider_rejected_before_any_work(self, tmp_path):
        with pytest.raises(KirakException) as exc_info:
            await _upload(_two_local(tmp_path), provider="s3")
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        assert exc_info.value.status_code == 400

    async def test_unlisted_provider_wins_over_invalid_file(self, tmp_path):
        params = {"file": b"", "filename": "a.txt", "path": "files/a.txt", "provider": "nope"}
        with pytest.raises(KirakException) as exc_info:
            await _upload_file(_two_local(tmp_path), "storage", params, SYSTEM_USER)
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"


class TestImageSelection:
    def _params(self, provider=None, thumbnails=None):
        return {
            "file": _png_bytes(), "filename": "x.png", "path": "images/x.png",
            "thumbnails": thumbnails, "provider": provider,
        }

    async def test_thumbnails_true_without_a_default_names_the_kirak_json_setting(self, tmp_path):
        with pytest.raises(ValidationError) as exc_info:
            await _upload_image(_two_local(tmp_path), "storage", self._params("archive", True), SYSTEM_USER)
        assert "storage.default_thumbnails" in str(exc_info.value)
        assert "kirak.json" in str(exc_info.value)
        assert "KIRAK_STORAGE" not in str(exc_info.value)

    async def test_image_goes_to_selected_provider(self, tmp_path):
        result = await _upload_image(_two_local(tmp_path), "storage", self._params("archive"), SYSTEM_USER)
        assert result["data"]["provider"] == "archive"
        assert result["data"]["original"] == "/media/archive/images/x.png"
        assert (tmp_path / "archive" / "images" / "x.png").exists()
        assert not (tmp_path / "main").exists()

    async def test_thumbnails_use_the_same_provider_as_the_original(self, tmp_path):
        sizes = [{"name": "sm", "width": 10, "height": 10}]
        result = await _upload_image(
            _two_local(tmp_path), "storage", self._params("archive", sizes), SYSTEM_USER
        )
        assert result["data"]["provider"] == "archive"
        assert list((tmp_path / "archive" / "images").rglob("sm.*"))
        assert not (tmp_path / "main").exists()

    async def test_background_thumbnails_use_the_selected_provider(self, tmp_path):
        storage = _two_local(tmp_path, thumbnail_mode="background")
        tasks = []
        background = SimpleNamespace(add_task=lambda fn, *a, **k: tasks.append((fn, a, k)))
        params = self._params("archive", [{"name": "sm", "width": 10, "height": 10}])
        params["background_tasks"] = background
        result = await _upload_image(storage, "storage", params, SYSTEM_USER)
        assert result["data"]["processing"] is True
        assert result["data"]["provider"] == "archive"
        fn, args, kwargs = tasks[0]
        await fn(*args, **kwargs)
        assert list((tmp_path / "archive" / "images").rglob("sm.*"))
        assert not (tmp_path / "main").exists()

    async def test_unlisted_provider_rejected_before_image_processing(self, tmp_path):
        params = self._params("nope")
        params["file"] = b"not an image at all"
        with pytest.raises(KirakException) as exc_info:
            await _upload_image(_two_local(tmp_path), "storage", params, SYSTEM_USER)
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"


@pytest.mark.usefixtures("as_system")
class TestDefaultThumbnails:
    """thumbnails: true makes storage.default_thumbnails, through the params check of a real call."""

    async def test_from_python(self, tmp_path):
        storage = _two_local(tmp_path, default_thumbnails="sm:10x10,md:20x20")
        result = await storage.upload_image({"file": _png_bytes(), "filename": "x.png", "path": "images/x.png",
                                             "thumbnails": True})
        assert set(result["data"]["thumbnails"]) == {"sm", "md"}

    def test_from_the_upload_route(self, tmp_path):
        app = FastAPI()
        app.include_router(get_router(_two_local(tmp_path, default_thumbnails="sm:10x10")), prefix="/storage")
        with patch("kirak.storage.router.resolve_caller", return_value=SYSTEM_USER), \
                patch("kirak.storage.router._check_upload_rate_limit", return_value=(None, None)):
            response = TestClient(app).post("/storage/upload/image", files={"file": ("x.png", _png_bytes(), "image/png")},
                                            data={"path": "images/x.png", "thumbnails": "true"})
        assert response.status_code == 200, response.text
        assert set(response.json()["data"]["thumbnails"]) == {"sm"}


@pytest.mark.usefixtures("as_system")
class TestOtherOperations:
    async def test_delete_only_touches_the_selected_instance(self, tmp_path):
        storage = _two_local(tmp_path)
        await _upload(storage, provider="main")
        await _upload(storage, provider="archive")
        await storage.delete({"path": "files/a.txt", "provider": "archive"})
        assert not (tmp_path / "archive" / "files" / "a.txt").exists()
        assert (tmp_path / "main" / "files" / "a.txt").exists()

    async def test_delete_default_leaves_the_other_instance(self, tmp_path):
        storage = _two_local(tmp_path)
        await _upload(storage, provider="main")
        await _upload(storage, provider="archive")
        await storage.delete({"path": "files/a.txt"})
        assert not (tmp_path / "main" / "files" / "a.txt").exists()
        assert (tmp_path / "archive" / "files" / "a.txt").exists()

    async def test_get_url_uses_the_selected_instance(self, tmp_path):
        result = await _two_local(tmp_path).get_url({"path": "files/a.txt", "provider": "archive"})
        assert result["data"]["url"] == "/media/archive/files/a.txt"

    async def test_list_uses_the_selected_instance(self, tmp_path):
        storage = _two_local(tmp_path)
        await _upload(storage, provider="archive")
        assert (await storage.list({"provider": "archive"}))["data"]["files"][0]["path"] == "files/a.txt"
        assert (await storage.list({}))["data"]["files"] == []

    @pytest.mark.parametrize("call", ["delete", "get_url", "list"])
    async def test_unlisted_provider_is_a_400_not_a_generic_500(self, tmp_path, call):
        storage = _two_local(tmp_path)
        params = {"path": "files/a.txt", "provider": "nope"}
        with pytest.raises(KirakException) as exc_info:
            await getattr(storage, call)(params)
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        assert exc_info.value.status_code == 400


class TestConfigAndRegistration:
    def test_empty_config_fails_validation(self):
        with pytest.raises(ConfigurationError, match="No storage providers configured"):
            _storage({}, default=None).provider_sets()[0].validate()

    def test_custom_type_can_be_registered(self):
        class Memory(StorageProvider):
            TYPE_NAME = "memory"

            async def upload(self, file_bytes, path, content_type="application/octet-stream"):
                return f"mem://{path}"

            async def delete(self, path):
                return True

            async def get_url(self, path, expires=None):
                return f"mem://{path}"

            async def list_files(self, prefix=""):
                return []

        storage = _storage({"main": {"type": "memory"}})
        storage.register_provider("memory", Memory)
        storage.provider_sets()[0].validate()
        assert isinstance(storage._get_provider(), Memory)

    def test_register_as_decorator_and_must_subclass(self):
        storage = _storage({})
        with pytest.raises(TypeError, match="must subclass StorageProvider"):
            storage.register_provider("bad", object)
        with pytest.raises(ValueError, match="already registered"):
            storage.register_provider("local", StorageProvider)

    def test_s3_secrets_come_from_instance_scoped_env(self, monkeypatch, aws_env):
        monkeypatch.setenv("KIRAK_STORAGE_MAIN_ACCESS_KEY", "main-key")
        monkeypatch.setenv("KIRAK_STORAGE_MAIN_SECRET_KEY", "main-secret")
        monkeypatch.setenv("KIRAK_STORAGE_ARCHIVE_ACCESS_KEY", "archive-key")
        monkeypatch.setenv("KIRAK_STORAGE_ARCHIVE_SECRET_KEY", "archive-secret")
        storage = _storage({
            "main": {"type": "aws", "aws_bucket": "app-assets"},
            "archive": {"type": "aws", "aws_bucket": "app-archive"},
        })
        main, archive = storage._get_provider("main"), storage._get_provider("archive")
        assert (main.bucket, main.config["access_key"]) == ("app-assets", "main-key")
        assert (archive.bucket, archive.config["access_key"]) == ("app-archive", "archive-key")
        assert archive.config["secret_key"] == "archive-secret"
        assert main.config["secret_key"] == "main-secret"

    def test_s3_requires_a_bucket(self):
        with pytest.raises(ConfigurationError, match="aws_bucket"):
            _storage({"main": {"type": "aws"}})._get_provider("main")

    def test_wasabi_gets_its_default_endpoint(self, aws_env):
        provider = _storage({"main": {"type": "wasabi", "aws_bucket": "b"}})._get_provider("main")
        assert provider.config["endpoint_url"] == "https://s3.wasabisys.com"


class TestStaticMounts:
    def _mounted_app(self, storage):
        app = FastAPI()
        storage.after_mount(app)
        return app

    def test_every_local_instance_mounts_at_its_own_prefix(self, tmp_path):
        storage = _two_local(tmp_path)
        (tmp_path / "main").mkdir()
        (tmp_path / "archive").mkdir()
        (tmp_path / "main" / "a.txt").write_text("from main")
        (tmp_path / "archive" / "a.txt").write_text("from archive")
        client = TestClient(self._mounted_app(storage))
        assert client.get("/media/main/a.txt").text == "from main"
        assert client.get("/media/archive/a.txt").text == "from archive"

    def test_non_default_local_instance_is_still_mounted(self, tmp_path):
        storage = _storage(
            {
                "cloud": {"type": "aws", "aws_bucket": "b"},
                "local": {"type": "local", "upload_dir": str(tmp_path / "up"), "visibility": "public"},
            },
            default="cloud",
        )
        (tmp_path / "up").mkdir()
        (tmp_path / "up" / "a.txt").write_text("hi")
        assert TestClient(self._mounted_app(storage)).get("/media/local/a.txt").text == "hi"

    def test_mounting_does_not_instantiate_remote_providers(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "boto3", None)  # would raise if an aws instance were built
        storage = _storage(
            {
                "cloud": {"type": "aws", "aws_bucket": "b"},
                "local": {"type": "local", "upload_dir": str(tmp_path), "visibility": "public"},
            },
            default="cloud",
        )
        self._mounted_app(storage)

    def test_no_bare_media_mount_remains(self, tmp_path):
        storage = _two_local(tmp_path)
        (tmp_path / "main").mkdir()
        (tmp_path / "main" / "a.txt").write_text("x")
        assert TestClient(self._mounted_app(storage)).get("/media/a.txt").status_code == 404


@pytest.mark.usefixtures("as_system")
class TestVisibility:
    """Private is the default: a local instance serves files only through a signed route."""

    @pytest.fixture(autouse=True)
    def _signing_key(self, monkeypatch):
        monkeypatch.setenv("KIRAK_STORAGE_URL_SIGNING_KEY", "test-signing-key")

    async def test_private_is_the_default_and_urls_are_signed(self, tmp_path):
        storage = _two_local(tmp_path, visibility=None)  # no visibility key -> default private
        result = await _upload(storage, provider="main")
        assert result["data"]["url"].startswith("/media/main/files/a.txt?")
        assert "sig=" in result["data"]["url"]
        assert result["data"]["path"] == "files/a.txt"  # canonical key to persist

    async def test_private_file_needs_a_valid_signature_to_download(self, tmp_path):
        from urllib.parse import urlsplit

        storage = _two_local(tmp_path, visibility=None)
        url = (await _upload(storage, provider="main"))["data"]["url"]
        app = FastAPI()
        storage.after_mount(app)
        client = TestClient(app)
        signed = urlsplit(url)
        assert client.get(f"{signed.path}?{signed.query}").content == b"hello"
        assert client.get(signed.path).status_code == 403

    def test_private_without_a_signing_key_fails_to_mount(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KIRAK_STORAGE_URL_SIGNING_KEY", raising=False)
        monkeypatch.delenv("KIRAK_AUTH_JWT_SECRET_KEY", raising=False)
        storage = _two_local(tmp_path, visibility=None)
        with pytest.raises(ConfigurationError, match="signing key"):
            storage.after_mount(FastAPI())


class _FakeStorage:
    """Records what the routes hand to the module."""

    def __init__(self):
        self.calls = []
        self.auth = MagicMock()
        self.auth.kirak = None
        self.auth.logger = logging.getLogger("test")
        self.auth.config = MagicMock(cookie_name="")

    def _record(self, name):
        async def call(params):
            self.calls.append((name, params))
            return {"status": "success", "data": {}}
        return call

    def __getattr__(self, name):
        if name in {"upload_image", "upload_file", "delete", "get_url", "list"}:
            return self._record(name)
        raise AttributeError(name)


class TestRoutes:
    def _client(self):
        fake = _FakeStorage()
        app = FastAPI()

        @app.exception_handler(KirakException)
        async def _handler(request, exc):
            return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

        app.include_router(get_router(fake), prefix="/storage")
        return TestClient(app), fake

    def _auth(self):
        return contextlib.nullcontext()

    def _headers(self):
        from kirak.auth.utils.jwt import generate_access_token
        token = generate_access_token({"id": 1, "email": "admin@test.com", "role": "admin"})
        return {"Authorization": f"Bearer {token}"}

    def test_upload_file_passes_provider_form_field(self):
        client, fake = self._client()
        with self._auth():
            client.post(
                "/storage/upload/file", headers=self._headers(),
                files={"file": ("a.pdf", b"x", "application/pdf")},
                data={"path": "a.pdf", "provider": "archive"},
            )
        assert fake.calls[0][1]["provider"] == "archive"

    def test_upload_image_passes_provider_form_field(self):
        client, fake = self._client()
        with self._auth():
            client.post(
                "/storage/upload/image", headers=self._headers(),
                files={"file": ("a.png", _png_bytes(), "image/png")},
                data={"path": "a.png", "provider": "archive"},
            )
        assert fake.calls[0][1]["provider"] == "archive"

    def test_provider_is_optional_on_uploads(self):
        client, fake = self._client()
        with self._auth():
            client.post(
                "/storage/upload/file", headers=self._headers(),
                files={"file": ("a.pdf", b"x", "application/pdf")}, data={"path": "a.pdf"},
            )
        assert fake.calls[0][1]["provider"] is None

    def test_delete_url_and_list_pass_provider_query_param(self):
        client, fake = self._client()
        with self._auth():
            client.delete("/storage/delete?path=a.pdf&provider=archive", headers=self._headers())
            client.get("/storage/url?path=a.pdf&provider=archive", headers=self._headers())
            client.get("/storage/list?prefix=x&provider=archive", headers=self._headers())
            client.get("/storage/list", headers=self._headers())
        by_name = [(name, params["provider"]) for name, params in fake.calls]
        assert by_name == [
            ("delete", "archive"), ("get_url", "archive"), ("list", "archive"), ("list", None),
        ]
