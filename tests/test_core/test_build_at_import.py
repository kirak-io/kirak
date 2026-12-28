# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""DEPLOY-W-7: where the host saves the process after import (a Worker's snapshot),
create_kirak_app() builds Kirak when it is called and the lifespan only connects and starts.
A real app on SQLite; the default (build in the lifespan) is covered by every other app test."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from kirak.cli.ddl import generate_create_table
from kirak.core import runtime
from kirak.core.exceptions import ConfigurationError
from kirak.kirak_instance import create_kirak_app

POSTS = {"table": "posts", "id_type": "integer", "schema": {"title": {"type": "string", "max_length": 50}},
         "access": {"fetch": [{"role": "guest"}]}}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "build at import", "modules": [],
        "database": {"type": "sqlite", "name": "app.db"},
    }), encoding="utf-8")
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "posts.json").write_text(json.dumps(POSTS), encoding="utf-8")
    db = sqlite3.connect(tmp_path / "app.db")
    for statement in generate_create_table("posts", POSTS, "sqlite").split(";\n"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT INTO posts (title) VALUES ('first')")
    db.commit()
    db.close()
    return tmp_path


@pytest.fixture
def at_import(monkeypatch):
    monkeypatch.setattr(runtime, "_build_at_import", True)


def test_kirak_is_built_when_the_app_is_created(project, at_import):
    registered = []
    app = create_kirak_app(models_path="./models/", on_kirak_ready=lambda kirak: registered.append(kirak))

    kirak = app.state.kirak
    assert registered == [kirak]
    assert {"auth", "crud"} <= set(kirak._route_owners.values())  # routers mounted
    assert kirak.db is not None and not kirak._connected  # the driver is not connected yet

    with TestClient(app) as client:
        assert kirak._connected
        assert [p["title"] for p in client.get("/posts/fetch").json()["data"]] == ["first"]
    assert app.state.kirak is kirak  # the lifespan used the built Kirak, built nothing new


def test_by_default_kirak_is_built_in_the_lifespan(project):
    app = create_kirak_app(models_path="./models/")

    assert not hasattr(app.state, "kirak")
    with TestClient(app) as client:
        assert client.get("/posts/fetch").status_code == 200


def _app_with_reports(app):
    @app.get("/reports/fetch")
    async def reports():
        return {"own": True}
    return app


def test_a_route_added_after_the_app_is_not_caught_by_crud(project, at_import):
    app = _app_with_reports(create_kirak_app(models_path="./models/"))

    with TestClient(app) as client:
        assert client.get("/reports/fetch").json() == {"own": True}
        assert client.get("/posts/fetch").status_code == 200


def test_without_moving_the_routes_crud_would_catch_it(project, at_import, monkeypatch):
    """The control for the test above: Kirak's routes first, CRUD's /{model_name}/fetch wins."""
    import kirak.kirak_instance as instance
    monkeypatch.setattr(instance, "_move_routes_after", lambda app, routes: None)
    app = _app_with_reports(create_kirak_app(models_path="./models/"))

    with TestClient(app) as client:
        assert client.get("/reports/fetch").json() != {"own": True}


def _fail_once(monkeypatch, target, name):
    real, calls = getattr(target, name), []

    def first_call_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("passing failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, first_call_fails)


def test_a_startup_that_failed_connecting_is_retried(project, at_import, monkeypatch):
    """A Worker runs the lifespan again on the next request: the routes are moved only once."""
    app = _app_with_reports(create_kirak_app(models_path="./models/"))
    _fail_once(monkeypatch, app.state.kirak.db, "connect")

    with pytest.raises(RuntimeError, match="passing failure"):
        with TestClient(app):
            pass
    order = list(app.router.routes)
    with TestClient(app) as client:
        assert list(app.router.routes) == order
        assert client.get("/reports/fetch").json() == {"own": True}
        assert client.get("/posts/fetch").status_code == 200


def test_a_startup_that_failed_after_connecting_is_retried(project, at_import, monkeypatch):
    app = create_kirak_app(models_path="./models/")
    kirak = app.state.kirak
    _fail_once(monkeypatch, kirak.auth, "start_account_purge")

    with pytest.raises(RuntimeError, match="passing failure"):
        with TestClient(app):
            pass
    assert not kirak._connected  # the retry starts unconnected
    with TestClient(app) as client:
        assert client.get("/posts/fetch").status_code == 200


def test_an_async_on_kirak_ready_is_refused(project, at_import):
    async def on_kirak_ready(kirak):
        pass

    with pytest.raises(ConfigurationError, match="on_kirak_ready must be a plain function"):
        create_kirak_app(models_path="./models/", on_kirak_ready=on_kirak_ready)


def test_a_bad_module_fails_when_the_app_is_created(project, at_import):
    (project / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "x", "modules": ["nope"], "database": {"type": "sqlite", "name": "app.db"},
    }), encoding="utf-8")

    with pytest.raises(ValueError, match="'nope' is not a Kirak module"):
        create_kirak_app(models_path="./models/")


def _use_modules(project, modules, **sections):
    (project / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "x", "modules": modules, "database": {"type": "sqlite", "name": "app.db"},
        **sections,
    }), encoding="utf-8")


STRIPE = {"payments": {"default_provider": "stripe", "providers": {"stripe": {"type": "stripe"}}}}


def test_import_kirak_does_not_load_pydantic_ai():
    """pydantic_ai (about 23 MB) is loaded when an agent is built, not by `import kirak`."""
    import subprocess
    import sys

    code = "import sys, kirak; print('pydantic_ai' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          check=True).stdout.strip() == "False"


def test_providers_are_checked_but_not_built_at_import(project, at_import, monkeypatch):
    """A provider's instance opens its HTTP client: built on first use, out of the snapshot."""
    monkeypatch.setenv("KIRAK_PAYMENT_STRIPE_SECRET_KEY", "sk_test_x")
    _use_modules(project, ["payments"], **STRIPE)

    kirak = create_kirak_app(models_path="./models/").state.kirak

    assert all(not providers.created() for providers in kirak.payments.provider_sets())
    assert kirak.payments.provider_sets()[0].get("stripe") is not None  # first use builds it


def test_a_bad_provider_config_still_fails_at_import(project, at_import):
    _use_modules(project, ["payments"], payments={"default_provider": "p", "providers": {"p": {"type": "nope"}}})

    with pytest.raises(ConfigurationError, match="unknown type 'nope'"):
        create_kirak_app(models_path="./models/")


def test_by_default_providers_are_built_at_startup(project, monkeypatch):
    """On a server, a provider that cannot be built stops the app before it serves."""
    monkeypatch.setenv("KIRAK_PAYMENT_STRIPE_SECRET_KEY", "sk_test_x")
    _use_modules(project, ["payments"], **STRIPE)
    app = create_kirak_app(models_path="./models/")

    with TestClient(app):
        assert all(providers.created() for providers in app.state.kirak.payments.provider_sets())


def _agent(project, name="helper", **fields):
    (project / "agents").mkdir(exist_ok=True)
    agent = {"name": name, "description": "x", "model": "google:gemini-3.5-flash", "instructions": "x",
             "access": "Guest", "conversation": False, **fields}
    (project / "agents" / f"{name}.json").write_text(json.dumps(agent), encoding="utf-8")


def test_agents_are_read_but_not_built_at_import(project, at_import, monkeypatch):
    """The agent files are read (routes); the pydantic-ai agent is built on first use."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")  # the first build checks the model's key
    _use_modules(project, ["ai"])
    _agent(project)

    app = create_kirak_app(models_path="./models/")

    kirak = app.state.kirak
    assert kirak.ai._kirak_agents == {}
    assert "/ai/agents/helper/run" in app.openapi()["paths"]
    assert kirak.ai.agent("helper").defn.name == "helper"  # first use builds it


def test_a_bad_agent_file_still_fails_at_import(project, at_import):
    _use_modules(project, ["ai"])
    _agent(project, access="Nobody")

    with pytest.raises(Exception, match="helper"):
        create_kirak_app(models_path="./models/")


TICK = {"scheduler": {"mode": "tick", "default_provider": "db",
                      "providers": {"db": {"type": "database"}}}}


def _registers_cron(expr):
    def on_kirak_ready(kirak):
        @kirak.scheduler.cron(expr)
        async def heartbeat(payload):
            pass
    return on_kirak_ready


def test_a_cron_under_the_tick_minimum_fails_at_import(project, at_import):
    """Tick mode refuses a cron that fires closer together than min_interval_seconds (900 s
    by default). The refusal has to happen while the app is built: where the host builds at import,
    startup runs on the first request, and a free tenant's dispatcher turns the error into an opaque
    502 and rolls the deploy back, so the owner never learns the cron was the problem."""
    _use_modules(project, ["scheduler"], **TICK)

    with pytest.raises(ConfigurationError, match="below the minimum of 900 s"):
        create_kirak_app(models_path="./models/", on_kirak_ready=_registers_cron("* * * * *"))


def test_a_cron_on_the_tick_minimum_is_accepted_at_import(project, at_import):
    """The control: hourly clears the 900 s floor, so the app builds."""
    _use_modules(project, ["scheduler"], **TICK)

    app = create_kirak_app(models_path="./models/", on_kirak_ready=_registers_cron("0 * * * *"))

    assert "heartbeat" in app.state.kirak.scheduler._cron_registry


def test_loops_mode_has_no_floor_at_import(project, at_import):
    """The floor is a tick-mode rule: a server polling its own queue can fire every minute."""
    _use_modules(project, ["scheduler"], scheduler={"default_provider": "db",
                                                    "providers": {"db": {"type": "database"}}})

    app = create_kirak_app(models_path="./models/", on_kirak_ready=_registers_cron("* * * * *"))

    assert "heartbeat" in app.state.kirak.scheduler._cron_registry


def test_connect_still_prepares_an_unprepared_kirak(project):
    """The manual path (Kirak(...), await connect(), mount_routers()) is unchanged."""
    import asyncio

    from fastapi import FastAPI

    from kirak.kirak_instance import Kirak

    kirak = Kirak(app=FastAPI(), models_path="./models/")

    async def run():
        await kirak.connect()
        with pytest.raises(RuntimeError, match="already connected"):
            await kirak.connect()
        await kirak.disconnect()

    asyncio.run(run())
    assert kirak.db is None and not kirak._connected
