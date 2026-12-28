# SPDX-License-Identifier: Apache-2.0
"""App settings live in kirak.json in the project root: the API's title, description and
version, CORS, modules and the routes block. The app factories take only code."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import APIRouter, FastAPI

from kirak.core.manifest import KirakManifest, RoutesManifest, load_manifest
from kirak.kirak_instance import Kirak, create_auth_app, create_kirak_app


def _write(directory, data):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "kirak.json").write_text(json.dumps(data), encoding="utf-8")


class TestProjectRoot:
    def test_read_from_the_working_directory(self, tmp_path, monkeypatch):
        _write(tmp_path, {"title": "Shop"})
        monkeypatch.chdir(tmp_path)
        assert load_manifest().title == "Shop"

    def test_a_kirak_json_next_to_the_models_is_not_read(self, tmp_path, monkeypatch):
        _write(tmp_path / "models", {"title": "Shop"})
        monkeypatch.chdir(tmp_path)
        with pytest.raises(FileNotFoundError, match="next to main.py"):
            load_manifest()


class TestDefaults:
    def test_identity_and_routes(self, tmp_path):
        _write(tmp_path, {})
        m = load_manifest(tmp_path)
        assert (m.title, m.description, m.version) == ("Kirak API", "", "1.0.0")
        assert m.routes == RoutesManifest(crud_prefix="", auth_prefix=None, module_prefixes={})

    def test_routes_from_kirak_json(self, tmp_path):
        routes = {"crud_prefix": "/api", "auth_prefix": "/api/auth", "module_prefixes": {"payments": "/pay"}}
        _write(tmp_path, {"routes": routes})
        assert load_manifest(tmp_path).routes == RoutesManifest(**routes)


class TestRoutesSchema:
    @pytest.mark.parametrize("routes", [
        {"crud_prefix": "api"},
        {"crud_prefix": "/api/"},
        {"auth_prefix": ""},
        {"auth_prefix": "/auth/"},
        {"module_prefixes": {"payments": "pay"}},
        {"module_prefixes": {"unknown": "/x"}},
        {"prefix": "/api"},
    ])
    def test_invalid_routes_are_rejected(self, tmp_path, routes):
        _write(tmp_path, {"routes": routes})
        with pytest.raises(ValueError, match="routes"):
            load_manifest(tmp_path)


class TestFactoriesTakeNoSettings:
    @pytest.mark.parametrize("name, key", [
        ("title", "title"),
        ("version", "version"),
        ("enable_cors", "cors.enabled"),
        ("cors_origins", "cors.origins"),
        ("modules", "modules"),
        ("kirak_prefix", "routes.crud_prefix"),
        ("auth_prefix", "routes.auth_prefix"),
        ("module_prefixes", "routes.module_prefixes"),
    ])
    def test_a_setting_argument_names_its_kirak_json_key(self, name, key):
        with pytest.raises(TypeError, match=f"{name} -> {key}"):
            create_kirak_app(models_path="./models/", **{name: "x"})

    def test_create_auth_app_too(self):
        with pytest.raises(TypeError, match="auth_prefix -> routes.auth_prefix"):
            create_auth_app(auth_prefix="/api/auth")


def _router(path):
    router = APIRouter()
    router.add_api_route(path, lambda: {}, methods=["GET"])
    return router


def _paths(routes, prefix=""):
    """Every route path; Starlette 1.3+ keeps included routers wrapped instead of flattened."""
    paths = set()
    for route in routes:
        if hasattr(route, "path"):
            paths.add(prefix + route.path)
        elif hasattr(route, "original_router"):
            paths |= _paths(route.original_router.routes, prefix + route.include_context.prefix)
    return paths


class TestMountRoutersReadsRoutes:
    def _mount(self, **routes):
        fake = MagicMock()
        fake.app = FastAPI()
        fake.manifest = KirakManifest(routes=RoutesManifest(**routes))
        fake._crud_engine.router.return_value = _router("/posts/fetch")
        fake.auth = SimpleNamespace(slug="auth", mount_path="/auth", router=lambda: _router("/login"))
        fake.payments = SimpleNamespace(slug="payments", router=lambda: _router("/initiate"),
                                        after_mount=lambda app: None)
        Kirak.mount_routers(fake, modules=["payments"])
        return _paths(fake.app.routes)

    def test_defaults(self):
        paths = self._mount()
        assert {"/posts/fetch", "/auth/login", "/payments/initiate"} <= paths

    def test_prefixes(self):
        paths = self._mount(crud_prefix="/api", auth_prefix="/api/auth", module_prefixes={"payments": "/pay"})
        assert {"/api/posts/fetch", "/api/auth/login", "/pay/initiate"} <= paths
