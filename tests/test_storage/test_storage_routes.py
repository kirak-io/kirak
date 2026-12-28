# SPDX-License-Identifier: Apache-2.0
"""Storage routes in a full Kirak app, next to the CRUD router."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import kirak.auth.operations.get_current_user as current_user_ops
import kirak.auth.utils.token_blacklist as blacklist


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from kirak.kirak_instance import Kirak

    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", "eUpzcZtlXf8i2g3a1a8Wz0dE0rZmX9aY6mQJkq9w1YU=")
    monkeypatch.chdir(tmp_path)

    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "posts.json").write_text(json.dumps({"table": "posts", "schema": {"title": {"type": "string"}}}))
    (tmp_path / "kirak.json").write_text(json.dumps({
        "database": {"name": "x"}, "modules": ["storage"],
        "storage": {"default_provider": "local",
                    "providers": {"local": {"type": "local", "upload_dir": str(tmp_path / "uploads")}}},
    }))
    app = FastAPI()
    kirak = Kirak(app=app, models_path="./models/", enable_middleware=False)

    def _stub_db(*args, **kwargs):
        return MagicMock(connect=AsyncMock())

    with patch("kirak.db.create_db", _stub_db):
        asyncio.run(kirak.connect())
    kirak.mount_routers(modules=["storage"])
    return TestClient(app, raise_server_exceptions=False), tmp_path / "uploads"


def test_delete_reaches_the_storage_route(client):
    # CRUD's DELETE /{model_name}/delete was mounted first and answered 404 "Model storage not found".
    from kirak.auth.utils.jwt import generate_access_token

    c, uploads = client
    (uploads / "42" / "docs").mkdir(parents=True)
    (uploads / "42" / "docs" / "a.txt").write_text("hello")
    token = generate_access_token({"id": 42, "role": "user", "email": "u42@example.com"})
    r = c.delete("/storage/delete", params={"path": "docs/a.txt"}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"path": "42/docs/a.txt"}
    assert not (uploads / "42" / "docs" / "a.txt").exists()
