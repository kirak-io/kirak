# SPDX-License-Identifier: Apache-2.0
"""The request body limit counts the bytes received, so a chunked body (no
Content-Length) cannot get past it; the 413 is the standard envelope with the security
headers; the storage upload routes take their own, larger limit."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request

from kirak.kirak_instance import Kirak, create_app
from kirak.middleware.body_size import MAX_BODY_BYTES

MB = 1024 * 1024


def _app(limits=None):
    app = create_app(title="t")

    @app.post("/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    @app.post("/storage/upload/file")
    async def upload(request: Request):
        return {"size": len(await request.body())}

    if limits:
        app.state.body_size_limits = limits
    return app


async def _chunks(total, size=MB):
    sent = 0
    while sent < total:
        chunk = min(size, total - sent)
        sent += chunk
        yield b"x" * chunk


async def _post(app, path, **kwargs):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, **kwargs)


def _assert_too_large(response, limit):
    assert response.status_code == 413
    body = response.json()
    assert body["statusCode"] == 413 and body["status"] == "error"
    assert body["error"] == "PAYLOAD_TOO_LARGE"
    assert str(limit) in body["message"]
    assert response.headers.get("x-content-type-options") == "nosniff"


class TestDefaultLimit:
    async def test_a_chunked_body_over_the_limit_is_refused(self):
        response = await _post(_app(), "/echo", content=_chunks(MAX_BODY_BYTES + MB))
        _assert_too_large(response, MAX_BODY_BYTES)

    async def test_a_chunked_body_under_the_limit_is_read(self):
        response = await _post(_app(), "/echo", content=_chunks(2 * MB))
        assert response.status_code == 200 and response.json() == {"size": 2 * MB}

    async def test_a_declared_oversize_body_is_refused_before_reading(self):
        read = []

        async def body():
            read.append(True)
            yield b"x"

        response = await _post(_app(), "/echo", content=body(),
                               headers={"Content-Length": str(MAX_BODY_BYTES + 1)})
        _assert_too_large(response, MAX_BODY_BYTES)
        assert read == []

    async def test_a_body_at_the_limit_is_read(self):
        response = await _post(_app(), "/echo", content=b"x" * MAX_BODY_BYTES)
        assert response.status_code == 200


class TestRouteLimit:
    async def test_a_registered_path_takes_its_larger_limit(self):
        app = _app({"/storage/upload/file": 51 * MB})
        response = await _post(app, "/storage/upload/file", content=_chunks(30 * MB))
        assert response.status_code == 200 and response.json() == {"size": 30 * MB}

    async def test_other_paths_keep_the_default(self):
        app = _app({"/storage/upload/file": 51 * MB})
        _assert_too_large(await _post(app, "/echo", content=_chunks(30 * MB)), MAX_BODY_BYTES)

    async def test_the_registered_limit_still_applies(self):
        app = _app({"/storage/upload/file": 20 * MB})
        _assert_too_large(await _post(app, "/storage/upload/file", content=_chunks(30 * MB)), 20 * MB)


class TestStorageRegistersItsUploads:
    def test_storage_limits_follow_its_size_settings(self):
        from kirak.core.manifest import StorageManifest
        from kirak.storage.storage import MULTIPART_ALLOWANCE_BYTES, Storage

        storage = Storage.__new__(Storage)
        storage._config = StorageManifest(image_max_size="5mb", file_max_size="50mb")
        assert storage.body_size_limits() == {
            "/upload/image": 5 * MB + MULTIPART_ALLOWANCE_BYTES,
            "/upload/file": 50 * MB + MULTIPART_ALLOWANCE_BYTES,
        }

    def test_mount_routers_registers_them_under_the_module_prefix(self):
        from kirak.core.manifest import KirakManifest, RoutesManifest

        fake = MagicMock()
        fake.app = FastAPI()
        fake.manifest = KirakManifest(routes=RoutesManifest(module_prefixes={"storage": "/files"}))
        fake.auth = SimpleNamespace(slug="auth", mount_path="/auth", router=lambda: __import__("fastapi").APIRouter())
        fake.storage = SimpleNamespace(
            slug="storage", router=lambda: __import__("fastapi").APIRouter(), after_mount=lambda app: None,
            body_size_limits=lambda: {"/upload/file": 51 * MB})
        fake._register_body_size_limits = lambda module, prefix: Kirak._register_body_size_limits(fake, module, prefix)
        Kirak.mount_routers(fake, include_crud=False, modules=["storage"])
        assert fake.app.state.body_size_limits == {"/files/upload/file": 51 * MB}


class TestMultipartUpload:
    def _upload_app(self, limit):
        from fastapi import UploadFile

        app = create_app(title="t")

        @app.post("/storage/upload/file")
        async def upload(file: UploadFile):
            return {"size": len(await file.read())}

        app.state.body_size_limits = {"/storage/upload/file": limit}
        return app

    async def test_a_file_within_the_route_limit_uploads(self):
        files = {"file": ("big.bin", b"x" * (12 * MB), "application/octet-stream")}
        response = await _post(self._upload_app(20 * MB), "/storage/upload/file", files=files)
        assert response.status_code == 200 and response.json() == {"size": 12 * MB}

    async def test_a_file_over_the_route_limit_is_413(self):
        files = {"file": ("big.bin", b"x" * (25 * MB), "application/octet-stream")}
        response = await _post(self._upload_app(20 * MB), "/storage/upload/file", files=files)
        _assert_too_large(response, 20 * MB)


class TestConfiguredLimit:
    """The limit is kirak.json's max_body_mb (default 10); file_max_size defaults to 10mb."""

    def _project_app(self, tmp_path, monkeypatch, manifest):
        import json

        (tmp_path / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        app = create_app(title="t", models_path="models")

        @app.post("/echo")
        async def echo(request: Request):
            return {"size": len(await request.body())}

        return app

    async def test_max_body_mb_sets_the_limit(self, tmp_path, monkeypatch):
        app = self._project_app(tmp_path, monkeypatch, {"max_body_mb": 2})
        assert (await _post(app, "/echo", content=b"x" * MB)).status_code == 200
        _assert_too_large(await _post(app, "/echo", content=_chunks(3 * MB)), 2 * MB)

    async def test_a_larger_max_body_mb_lets_a_larger_body_through(self, tmp_path, monkeypatch):
        app = self._project_app(tmp_path, monkeypatch, {"max_body_mb": 25})
        response = await _post(app, "/echo", content=_chunks(20 * MB))
        assert response.status_code == 200 and response.json() == {"size": 20 * MB}

    async def test_without_the_setting_the_limit_is_10_mb(self, tmp_path, monkeypatch):
        app = self._project_app(tmp_path, monkeypatch, {})
        _assert_too_large(await _post(app, "/echo", content=_chunks(11 * MB)), 10 * MB)

    def test_the_defaults(self):
        from kirak.core.manifest import KirakManifest, StorageManifest

        assert KirakManifest().max_body_mb == 10
        assert MAX_BODY_BYTES == 10 * MB
        assert StorageManifest().file_max_size == "10mb"

    @pytest.mark.parametrize("value", [0, -1, "10", 1.5])
    def test_the_schema_wants_a_positive_integer(self, value):
        from kirak import schemas

        assert list(schemas.iter_errors("manifest", {"max_body_mb": value}))
        assert not list(schemas.iter_errors("manifest", {"max_body_mb": 25}))
