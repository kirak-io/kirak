"""A real Kirak app with its routers mounted, without a database: connect() gets a stub driver."""
import asyncio
import json
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI

POSTS = {
    "table": "posts",
    "soft_delete": True,
    "schema": {
        "title": {"type": "string", "required": True, "searchable": True, "max_length": 200},
        "status": {"type": "string", "enum": ["draft", "published"], "default": "draft"},
        "password": {"type": "string"},
        "user_id": {"type": "uuid", "required": True, "foreign_key": True,
                    "relationship": {"model": "users", "foreign_key": "id"}},
    },
    "access": {
        "fetch": [{"role": "guest"}],
        "search": [{"role": "guest"}],
        "create": [{"role": "user"}],
        "update": [{"role": "user", "condition": "user_id = {user_id}"}, {"role": "admin"}],
        "delete": [{"role": "user", "condition": "user_id = {user_id}"}],
        "destroy": [{"role": "admin"}],
        "fields": {"password": {"read": [], "write": ["user"]}},
    },
    "rate_limit": {"create": {"max_requests": 10, "window_seconds": 60, "per": "user"}},
}
TAGS = {  # hard delete, no searchable field
    "table": "tags",
    "schema": {"name": {"type": "string", "required": True, "unique": True}},
    "access": {"fetch": [{"role": "user"}], "create": [{"role": "admin"}]},
}
SECRETS = {"table": "secrets", "internal": True, "schema": {"value": {"type": "string"}},
           "access": {"fetch": [{"role": "admin"}]}}

MANIFEST = {"database": {"name": "docs_test"}, "title": "Docs Test API"}


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    """make_app(models=..., manifest=..., modules=..., custom=fn(app)) -> (kirak, app)."""
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", "eUpzcZtlXf8i2g3a1a8Wz0dE0rZmX9aY6mQJkq9w1YU=")
    monkeypatch.setenv("KIRAK_PAYMENT_MAIN_SECRET_KEY", "sk_test_docs")
    monkeypatch.chdir(tmp_path)

    def build(models: Optional[Dict[str, Any]] = None, manifest: Optional[Dict[str, Any]] = None,
              modules: Optional[List[str]] = None,
              custom: Optional[Callable[[FastAPI], None]] = None, kirak_prefix: str = "/api"):
        from kirak.kirak_instance import Kirak

        (tmp_path / "models").mkdir(exist_ok=True)
        for name, config in (models or {"posts": POSTS, "tags": TAGS, "secrets": SECRETS}).items():
            (tmp_path / "models" / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")
        manifest = {"routes": {"crud_prefix": kirak_prefix}, **(manifest or MANIFEST)}
        (tmp_path / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")

        app = FastAPI(title="Docs Test API")
        if custom:
            custom(app)
        kirak = Kirak(app=app, models_path="./models/", enable_middleware=False)

        def _stub_db(*args, **kwargs):
            return MagicMock(connect=AsyncMock())

        with patch("kirak.db.create_db", _stub_db):
            asyncio.run(kirak.connect())
        kirak.mount_routers(modules=modules or [])
        return kirak, app

    return build
