# SPDX-License-Identifier: Apache-2.0
"""Tests for Storage module methods and create_storage_provider factory."""
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from kirak.storage.storage import Storage
from kirak.storage.router import get_router
from kirak.storage.providers.registry import create_storage_registry
from kirak.storage.services.local import LocalProvider
from kirak.kirak_instance import create_app
from kirak.core.exceptions import KirakException


class TestStorageRouterAuth:
    def _client(self):
        s = Storage()
        s.auth = None
        s._get_provider = MagicMock(return_value=AsyncMock())
        s._config = MagicMock(default_thumbnails=None)
        app = create_app(title="t")
        app.include_router(get_router(s), prefix="/storage")
        return TestClient(app, raise_server_exceptions=False)

    def test_upload_image_requires_auth(self):
        r = self._client().post(
            "/storage/upload/image",
            files={"file": ("x.jpg", b"data", "image/jpeg")},
            data={"path": "a/x.jpg"},
        )
        assert r.status_code == 401
        assert r.json()["status"] == "error"

    def test_upload_file_requires_auth(self):
        r = self._client().post(
            "/storage/upload/file",
            files={"file": ("x.pdf", b"data", "application/pdf")},
            data={"path": "a/x.pdf"},
        )
        assert r.status_code == 401

    def test_list_requires_auth(self):
        r = self._client().get("/storage/list")
        assert r.status_code == 401


@pytest.fixture()
def storage_with_mock_provider(tmp_path):
    """Return a Storage instance whose provider is a pre-wired AsyncMock."""
    s = Storage()
    mock_provider = AsyncMock()
    mock_provider.instance_name = "main"
    mock_provider.error_code = MagicMock(return_value=None)
    mock_provider.error_kind = MagicMock(return_value="unexpected")
    mock_provider.delete = AsyncMock(return_value=True)
    mock_provider.get_url = AsyncMock(return_value="/media/images/foo.jpg")
    mock_provider.list_files = AsyncMock(
        return_value=[{"path": "images/foo.jpg", "size": 100, "url": "/media/images/foo.jpg"}]
    )
    s._get_provider = MagicMock(return_value=mock_provider)
    s._config = MagicMock(default_thumbnails=None)
    return s, mock_provider


class TestUploadImageDictParams:
    async def test_dict_call_dispatches_with_same_fields(self):
        s = Storage()
        s.dispatch = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        await s.upload_image({
            "file": b"bytes", "path": "images/x.jpg", "filename": "x.jpg",
            "thumbnails": None, "background_tasks": None,
        })
        s.dispatch.assert_awaited_once_with(
            "storage", "upload_image",
            {"file": b"bytes", "filename": "x.jpg", "path": "images/x.jpg", "thumbnails": None,
             "background_tasks": None, "provider": None},
        )

    async def test_defaults_applied_when_omitted(self):
        s = Storage()
        s.dispatch = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        await s.upload_image({"file": b"bytes", "path": "images/x.jpg"})
        s.dispatch.assert_awaited_once_with(
            "storage", "upload_image",
            {"file": b"bytes", "filename": "image.jpg", "path": "images/x.jpg", "thumbnails": None,
             "background_tasks": None, "provider": None},
        )


class TestUploadFileDictParams:
    async def test_dict_call_dispatches_with_same_fields(self):
        s = Storage()
        s.dispatch = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        await s.upload_file({"file": b"bytes", "path": "files/x.pdf", "filename": "x.pdf"})
        s.dispatch.assert_awaited_once_with(
            "storage", "upload_file",
            {"file": b"bytes", "filename": "x.pdf", "path": "files/x.pdf", "provider": None},
        )

    async def test_defaults_applied_when_omitted(self):
        s = Storage()
        s.dispatch = AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}})
        await s.upload_file({"file": b"bytes", "path": "files/x.bin"})
        s.dispatch.assert_awaited_once_with(
            "storage", "upload_file",
            {"file": b"bytes", "filename": "file", "path": "files/x.bin", "provider": None},
        )


@pytest.mark.usefixtures("as_system")
class TestStorageDelete:
    async def test_delete_success(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        result = await storage.delete({"path": "images/foo.jpg"})
        assert result["status"] == "success"
        assert result["data"] == {"path": "images/foo.jpg"}
        provider.delete.assert_called_once_with("images/foo.jpg")

    async def test_delete_with_thumbnails_removes_every_variant_in_the_folder(self, tmp_path):
        s = Storage()
        mock_provider = AsyncMock()
        mock_provider.delete = AsyncMock(return_value=True)
        mock_provider.list_files = AsyncMock(return_value=[
            {"path": "images/thumbnails/foo/sm.jpg"},
            {"path": "images/thumbnails/foo/md.jpg"},
            {"path": "images/thumbnails/foo/banner_custom.jpg"},
        ])
        s._get_provider = MagicMock(return_value=mock_provider)
        s._config = MagicMock(default_thumbnails="sm:100x100,md:300x300")
        result = await s.delete({"path": "images/foo.jpg", "with_thumbnails": True})
        assert result["status"] == "success"
        mock_provider.list_files.assert_awaited_once_with("images/thumbnails/foo/")
        # original + 3 variants
        assert mock_provider.delete.call_count == 4

    async def test_delete_with_thumbnails_removes_custom_variants_without_default_thumbnails(
            self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        provider.list_files = AsyncMock(return_value=[{"path": "images/thumbnails/foo/banner_custom.jpg"}])
        storage._config.default_thumbnails = None
        await storage.delete({"path": "images/foo.jpg", "with_thumbnails": True})
        deleted = [c.args[0] for c in provider.delete.call_args_list]
        assert deleted == ["images/foo.jpg", "images/thumbnails/foo/banner_custom.jpg"]

    async def test_delete_provider_exception_raises(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        provider.delete.side_effect = RuntimeError("disk full")
        with pytest.raises(KirakException) as ei:
            await storage.delete({"path": "images/foo.jpg"})
        assert ei.value.status_code == 500

    async def test_delete_without_thumbnails_flag_skips_thumbnail_deletion(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        storage._config.default_thumbnails = "sm:100x100"
        result = await storage.delete({"path": "images/foo.jpg"})
        assert result["status"] == "success"
        provider.delete.assert_called_once_with("images/foo.jpg")
        provider.list_files.assert_not_called()


@pytest.mark.usefixtures("as_system")
class TestStorageGetUrl:
    async def test_get_url_success(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        result = await storage.get_url({"path": "images/foo.jpg"})
        assert result["status"] == "success"
        assert result["data"] == {"url": "/media/images/foo.jpg"}
        provider.get_url.assert_called_once_with("images/foo.jpg", expires=None)

    async def test_get_url_with_expiry(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        provider.get_url.return_value = "https://s3.example.com/signed?expires=3600"
        result = await storage.get_url({"path": "files/report.pdf", "expires": 3600})
        assert result["status"] == "success"
        provider.get_url.assert_called_once_with("files/report.pdf", expires=3600)

    async def test_get_url_provider_exception_raises(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        provider.get_url.side_effect = RuntimeError("network error")
        with pytest.raises(KirakException) as ei:
            await storage.get_url({"path": "images/foo.jpg"})
        assert ei.value.status_code == 500


@pytest.mark.usefixtures("as_system")
class TestStorageList:
    async def test_list_success(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        result = await storage.list({"prefix": "images/"})
        assert result["status"] == "success"
        assert len(result["data"]["files"]) == 1
        assert result["data"]["files"][0]["path"] == "images/foo.jpg"
        provider.list_files.assert_called_once_with("images/")

    async def test_list_empty_prefix(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        await storage.list({})
        provider.list_files.assert_called_once_with("")

    async def test_list_provider_exception_raises(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        provider.list_files.side_effect = RuntimeError("S3 error")
        with pytest.raises(KirakException) as ei:
            await storage.list({"prefix": "images/"})
        assert ei.value.status_code == 500


@pytest.mark.usefixtures("as_system")
class TestFailureCauses:
    """A corrupt image and a backend error both answered a bare 500."""

    async def test_a_corrupt_image_is_400(self):
        from kirak.core.manifest import StorageManifest

        s = Storage()
        provider = AsyncMock()
        s._get_provider = MagicMock(return_value=provider)
        s._config = StorageManifest()
        with pytest.raises(KirakException) as ei:
            await s.upload_image({"file": b"\x89PNG\r\n\x1a\n" + b"garbage" * 50, "path": "a/x.png",
                                  "filename": "x.png"})
        assert (ei.value.code, ei.value.status_code) == ("VALIDATION_ERROR", 400)
        provider.upload.assert_not_called()

    @staticmethod
    def _b2_rejecting_keys():
        from kirak.core.manifest import StorageManifest
        from kirak.storage.services.b2 import B2Provider
        from tests.aws_fake import mock_client

        provider = B2Provider({"name": "media", "aws_bucket": "assets", "aws_region": "us-west-004",
                               "access_key": "AKIDEXAMPLE", "secret_key": "secret"})
        refused = (403, {}, "<Error><Code>InvalidAccessKeyId</Code><Message>no</Message></Error>")
        mock_client(provider._client, [refused] * 5)
        s = Storage()
        s._get_provider = MagicMock(return_value=provider)
        s._config = StorageManifest()
        return s

    @pytest.mark.parametrize("call,message", [
        (lambda s: s.upload_file({"file": b"hello", "path": "a/x.txt", "filename": "x.txt"}), "File upload failed"),
        (lambda s: s.list({"prefix": "a/"}), "Failed to list files"),
        (lambda s: s.delete({"path": "a/x.txt"}), "Failed to delete file"),
    ])
    async def test_a_backend_error_names_its_code(self, call, message, aws_env):
        s = self._b2_rejecting_keys()
        with pytest.raises(KirakException) as ei:
            await call(s)
        # A refused key is Kirak's configuration: unavailable (502), not the caller's request.
        assert (ei.value.code, ei.value.status_code) == ("STORAGE_ERROR", 502)
        assert ei.value.message == "The provider is unavailable"
        assert ei.value.details == {"kind": "unavailable", "reason": f"{message}: Backblaze B2 answered InvalidAccessKeyId",
                                    "provider": "media", "provider_code": "InvalidAccessKeyId"}

    async def test_an_error_without_a_code_names_the_instance(self, storage_with_mock_provider):
        storage, provider = storage_with_mock_provider
        provider.list_files.side_effect = RuntimeError("disk gone")
        with pytest.raises(KirakException) as ei:
            await storage.list({"prefix": "a/"})
        assert (ei.value.code, ei.value.status_code, ei.value.details) == (
            "STORAGE_ERROR", 500, {"kind": "unexpected", "reason": "Failed to list files", "provider": "main"})


class TestStorageRegistry:
    def test_local_resolves_to_local_provider(self):
        assert create_storage_registry().resolve("local") is LocalProvider

    def test_type_is_case_insensitive(self):
        assert create_storage_registry().resolve("LOCAL") is LocalProvider

    def test_unknown_type_raises(self):
        with pytest.raises(KirakException) as ei:
            create_storage_registry().resolve("no_such_type")
        assert ei.value.code == "PROVIDER_UNKNOWN_TYPE"

    def test_aws_needs_no_boto3(self, monkeypatch, aws_env):
        # S3 and the six compatibles run on Kirak's own AWS client.
        import sys
        monkeypatch.setitem(sys.modules, "boto3", None)  # makes "import boto3" raise ImportError
        monkeypatch.setitem(sys.modules, "botocore", None)
        storage = Storage()
        storage._providers = _providers({"main": {"type": "aws", "aws_bucket": "b"}}, storage)
        assert storage._get_provider("main").bucket == "b"

    def test_builtin_types_registered(self):
        registry = create_storage_registry()
        assert all(registry.has(t) for t in ("local", "aws", "wasabi", "r2", "spaces", "cubbit", "ovh", "b2", "gcs", "azure"))


def _providers(entries, storage, default="main"):
    from kirak.core.providers import ProviderSet
    return ProviderSet(create_storage_registry(), default, entries, module=storage, env_prefix="KIRAK_STORAGE")


class TestLocalProviderGetUrlAndList:
    @pytest.fixture()
    def provider(self, tmp_path):
        return LocalProvider(config={"upload_dir": str(tmp_path), "visibility": "public"})

    async def test_get_url_returns_media_path(self, provider):
        url = await provider.get_url("images/foo.jpg")
        assert url == "/media/local/images/foo.jpg"

    async def test_get_url_ignores_expires(self, provider):
        url = await provider.get_url("files/doc.pdf", expires=3600)
        assert url == "/media/local/files/doc.pdf"

    async def test_list_files_empty_dir(self, provider):
        result = await provider.list_files("")
        assert result == []

    async def test_list_files_returns_uploaded_files(self, provider, tmp_path):
        await provider.upload(b"data", "a/b/file.txt", "text/plain")
        result = await provider.list_files("")
        paths = [f["path"] for f in result]
        assert any("file.txt" in p for p in paths)

    async def test_list_files_entry_has_required_keys(self, provider, tmp_path):
        await provider.upload(b"hello", "doc.txt", "text/plain")
        result = await provider.list_files("")
        assert len(result) == 1
        entry = result[0]
        assert "path" in entry
        assert "size" in entry
        assert "url" in entry
        assert entry["size"] == 5

    async def test_list_files_with_prefix(self, provider, tmp_path):
        await provider.upload(b"img", "images/foo.jpg", "image/jpeg")
        await provider.upload(b"pdf", "docs/report.pdf", "application/pdf")
        result = await provider.list_files("images/")
        assert len(result) == 1
        assert "foo.jpg" in result[0]["path"]


class TestCallerScoping:
    """Non-admin callers reach only keys under their own "{user_id}/" prefix, on every operation."""

    @pytest.fixture()
    def as_user(self):
        from kirak.core.context import set_user_context

        yield set_user_context
        # The async test ran in its own context copy, so its token cannot be reset here.
        set_user_context(None)

    async def test_delete_is_scoped_to_caller(self, storage_with_mock_provider, as_user):
        storage, provider = storage_with_mock_provider
        as_user({"id": 42, "role": "user"})
        result = await storage.delete({"path": "images/foo.jpg"})
        provider.delete.assert_called_once_with("42/images/foo.jpg")
        assert result["data"] == {"path": "42/images/foo.jpg"}

    async def test_scopes_the_user_shape_the_auth_module_resolves(self, storage_with_mock_provider, as_user):
        # get_auth_dependency resolves a Bearer caller to {"user_id", "email", "role", "token"}.
        storage, provider = storage_with_mock_provider
        as_user({"user_id": 42, "email": "a@b.c", "role": "user", "token": "t"})
        await storage.list({"prefix": "images/"})
        provider.list_files.assert_called_once_with("42/images/")

    async def test_delete_cannot_reach_another_users_key(self, storage_with_mock_provider, as_user):
        storage, provider = storage_with_mock_provider
        as_user({"id": 42, "role": "user"})
        await storage.delete({"path": "43/images/foo.jpg"})
        provider.delete.assert_called_once_with("42/43/images/foo.jpg")

    async def test_delete_thumbnails_are_scoped(self, as_user):
        s = Storage()
        provider = AsyncMock()
        s._get_provider = MagicMock(return_value=provider)
        s._config = MagicMock(default_thumbnails="sm:100x100")
        provider.list_files = AsyncMock(return_value=[{"path": "42/images/thumbnails/foo/sm.jpg"}])
        as_user({"id": 42, "role": "user"})
        await s.delete({"path": "images/foo.jpg", "with_thumbnails": True})
        provider.list_files.assert_awaited_once_with("42/images/thumbnails/foo/")
        assert [c.args[0] for c in provider.delete.call_args_list] == [
            "42/images/foo.jpg", "42/images/thumbnails/foo/sm.jpg",
        ]

    async def test_get_url_is_scoped_to_caller(self, storage_with_mock_provider, as_user):
        storage, provider = storage_with_mock_provider
        as_user({"id": 42, "role": "user"})
        await storage.get_url({"path": "43/private.pdf", "expires": 60})
        provider.get_url.assert_called_once_with("42/43/private.pdf", expires=60)

    async def test_list_is_scoped_to_caller(self, storage_with_mock_provider, as_user):
        storage, provider = storage_with_mock_provider
        as_user({"id": 42, "role": "user"})
        await storage.list({})
        provider.list_files.assert_called_once_with("42/")

    async def test_list_keeps_an_already_scoped_prefix(self, storage_with_mock_provider, as_user):
        storage, provider = storage_with_mock_provider
        as_user({"id": 42, "role": "user"})
        await storage.list({"prefix": "42/images/"})
        provider.list_files.assert_called_once_with("42/images/")

    async def test_admin_is_not_scoped(self, storage_with_mock_provider, as_user):
        storage, provider = storage_with_mock_provider
        as_user({"id": 1, "role": "admin"})
        await storage.delete({"path": "43/images/foo.jpg"})
        provider.delete.assert_called_once_with("43/images/foo.jpg")

    @pytest.mark.parametrize("role", ["admin", "system"])
    async def test_every_admin_tier_role_is_not_scoped(self, storage_with_mock_provider, as_user, role):
        storage, provider = storage_with_mock_provider
        as_user({"id": 1, "role": role})
        await storage.list({"prefix": "43/"})
        provider.list_files.assert_called_once_with("43/")

    async def test_signed_in_caller_without_a_user_id_is_refused(self, storage_with_mock_provider, as_user):
        # Leaving such a caller unscoped would give it every user's files.
        from kirak.core.exceptions import PermissionDenied

        storage, provider = storage_with_mock_provider
        as_user({"role": "user"})
        with pytest.raises(PermissionDenied):
            await storage.list({})
        provider.list_files.assert_not_called()

    @pytest.mark.parametrize("call", ["delete", "get_url", "list", "upload_file"])
    async def test_guest_is_refused(self, storage_with_mock_provider, as_user, call):
        # An MCP guest or an agent run for one looks like code that set no identity, and
        # delete / get_url / list are tool_safe, so a guest must not reach every file.
        from kirak.core.exceptions import AuthenticationError

        storage, provider = storage_with_mock_provider
        as_user({"role": "guest", "user_id": None})
        params = {"path": "43/images/foo.jpg", "file": b"x", "filename": "foo.txt"}
        with pytest.raises(AuthenticationError):
            await getattr(storage, call)(params)
        provider.delete.assert_not_called()
        provider.get_url.assert_not_called()
        provider.list_files.assert_not_called()
        provider.upload.assert_not_called()

    async def test_code_that_sets_no_identity_is_refused(self, storage_with_mock_provider):
        from kirak.core.exceptions import AuthenticationError

        storage, provider = storage_with_mock_provider
        with pytest.raises(AuthenticationError):
            await storage.list({})
        provider.list_files.assert_not_called()

    async def test_system_identity_uses_the_path_as_given(self, storage_with_mock_provider, as_system):
        storage, provider = storage_with_mock_provider
        await storage.delete({"path": "43/images/foo.jpg"})
        provider.delete.assert_called_once_with("43/images/foo.jpg")

    async def test_upload_file_is_scoped_to_caller(self, as_user):
        s = Storage()
        provider = AsyncMock()
        provider.upload = AsyncMock(return_value="/media/local/42/docs/a.txt")
        provider.instance_name = "local"
        s._get_provider = MagicMock(return_value=provider)
        s._config = MagicMock(file_allowed_types="txt", file_max_size="1mb")
        as_user({"id": 42, "role": "user"})
        await s.upload_file({"file": b"hello", "path": "docs/a.txt", "filename": "a.txt"})
        assert provider.upload.call_args.args[1] == "42/docs/a.txt"

    @pytest.mark.parametrize("path", ["../43/foo.jpg", "images/../../43/foo.jpg", "images\\..\\43\\foo.jpg"])
    async def test_parent_segments_are_rejected(self, storage_with_mock_provider, as_user, path):
        from kirak.core.exceptions import ValidationError

        storage, provider = storage_with_mock_provider
        as_user({"id": 42, "role": "user"})
        with pytest.raises(ValidationError):
            await storage.delete({"path": path})
        provider.delete.assert_not_called()

    async def test_hooks_fire_for_delete(self, storage_with_mock_provider, as_system):
        storage, _ = storage_with_mock_provider
        seen = []

        @storage.hook("after_delete")
        async def _after(result):
            seen.append(result["data"]["path"])
            return result

        await storage.delete({"path": "images/foo.jpg"})
        assert seen == ["images/foo.jpg"]


class TestRouterScoping:
    """Over HTTP, with real access tokens: the route's caller reaches dispatch and is scoped."""

    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        import logging
        from kirak.core.manifest import StorageManifest
        from kirak.middleware import RequestContextMiddleware

        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "k" * 48)
        auth = MagicMock(kirak=None, logger=logging.getLogger("test"))
        s = Storage(auth=auth)
        provider = LocalProvider({"name": "local", "upload_dir": str(tmp_path), "visibility": "public"})
        s._get_provider = MagicMock(return_value=provider)
        s._config = StorageManifest()
        app = create_app(title="t")
        app.add_middleware(RequestContextMiddleware)
        app.include_router(get_router(s), prefix="/storage")
        return TestClient(app, raise_server_exceptions=False), tmp_path

    @staticmethod
    def _headers(user_id, role="user"):
        from kirak.auth.utils.jwt import generate_access_token
        token = generate_access_token({"id": user_id, "role": role, "email": f"u{user_id}@example.com"})
        return {"Authorization": f"Bearer {token}"}

    def _upload(self, c, user_id, path):
        return c.post("/storage/upload/file", headers=self._headers(user_id),
                      files={"file": ("a.txt", b"hello", "text/plain")}, data={"path": path})

    def test_upload_lands_under_the_callers_id(self, client):
        c, root = client
        r = self._upload(c, 42, "docs/a.txt")
        assert r.status_code == 200
        assert r.json()["data"]["url"] == "/media/local/42/docs/a.txt"
        assert (root / "42" / "docs" / "a.txt").exists()

    def test_user_cannot_delete_another_users_file(self, client):
        c, root = client
        self._upload(c, 42, "docs/a.txt")
        c.delete("/storage/delete", headers=self._headers(43), params={"path": "42/docs/a.txt"})
        assert (root / "42" / "docs" / "a.txt").exists()

    def test_user_lists_only_own_files(self, client):
        c, _ = client
        self._upload(c, 42, "docs/a.txt")
        self._upload(c, 43, "docs/b.txt")
        r = c.get("/storage/list", headers=self._headers(43))
        assert [f["path"] for f in r.json()["data"]["files"]] == ["43/docs/b.txt"]

    def test_admin_lists_every_file(self, client):
        c, _ = client
        self._upload(c, 42, "docs/a.txt")
        self._upload(c, 43, "docs/b.txt")
        r = c.get("/storage/list", headers=self._headers(1, "admin"))
        assert sorted(f["path"] for f in r.json()["data"]["files"]) == ["42/docs/a.txt", "43/docs/b.txt"]
