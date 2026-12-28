# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An error inside `async with app.router.lifespan_context(app)` (a script or a one-off
command) still runs the shutdown. Without it monitoring's SQLite thread, which is not a daemon,
kept the process alive after the error."""
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.kirak_instance import create_auth_app, create_kirak_app

ROOT = Path(__file__).parents[2] / "kirak"
SCHEDULER = {"default_provider": "db", "providers": {"db": {"type": "database", "poll_interval": 1}}}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    (tmp_path / "models").mkdir()
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "lifespan", "modules": ["monitoring", "scheduler"],
        "database": {"type": "sqlite", "name": "app.db"}, "scheduler": SCHEDULER,
    }), encoding="utf-8")
    models = {**json.loads((ROOT / "auth" / "auth_models.json").read_text()),
              **json.loads((ROOT / "scheduler" / "scheduler_models.json").read_text())}
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in models.items():
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    db.commit()
    db.close()


THREAD_EXIT_SECONDS = 5


def _blocking_threads():
    return {t for t in threading.enumerate() if not t.daemon}


def _left_running(before):
    """The threads started since `before` that do not end; the SQLite driver closes its own
    without waiting for them."""
    started = _blocking_threads() - before
    for thread in started:
        thread.join(THREAD_EXIT_SECONDS)
    return [t for t in started if t.is_alive()]


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [
    lambda on_shutdown: create_kirak_app(models_path="./models/", on_shutdown=on_shutdown),
    lambda on_shutdown: create_auth_app(on_shutdown=on_shutdown),
], ids=["kirak_app", "auth_app"])
async def test_an_error_in_the_body_propagates_after_the_shutdown(project, create):
    shut_down = []
    app = create(shut_down.append)
    before = _blocking_threads()

    with pytest.raises(RuntimeError, match="the command failed"):
        async with app.router.lifespan_context(app):
            kirak = app.state.kirak
            raise RuntimeError("the command failed")

    assert shut_down == [app]
    assert kirak.db is None
    assert _left_running(before) == []
