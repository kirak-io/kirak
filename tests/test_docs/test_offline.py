"""describe_project: a project's module endpoints from its files, in a process of its own."""
import json
import os
import subprocess
import sys

import pytest

SCRIPT = ("import json, sys; from kirak.docs.offline import describe_project; "
          "print(json.dumps(describe_project(sys.argv[1])))")

POSTS = {"table": "posts", "schema": {"title": {"type": "string"}}, "access": {"fetch": [{"role": "guest"}]}}


def _project(tmp_path, manifest):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "posts.json").write_text(json.dumps(POSTS), encoding="utf-8")
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": "offline_test"}, **manifest}),
                                         encoding="utf-8")
    return tmp_path


def _describe(root):
    # No KIRAK_* secret in the child: describe_project must build without them
    env = {k: v for k, v in os.environ.items() if not k.startswith("KIRAK_")}
    done = subprocess.run([sys.executable, "-c", SCRIPT, str(root)], capture_output=True, text=True,
                          env=env, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


@pytest.fixture
def described(tmp_path):
    root = _project(tmp_path, {
        "modules": ["notifications", "scheduler"],
        "routes": {"module_prefixes": {"notifications": "/notify"}},
        "scheduler": {"default_provider": "db", "providers": {"db": {"type": "database", "poll_interval": 1}}},
    })
    return root, _describe(root)


def test_every_mounted_module_is_described_in_mount_order(described):
    _, answer = described
    names = [m["name"] for m in answer["modules"]]
    assert names[:2] == ["auth", "admin"]
    assert {"notifications", "scheduler"} <= set(names)


def test_endpoints_follow_kirak_json_prefixes(described):
    _, answer = described
    notify = next(m for m in answer["modules"] if m["name"] == "notifications")
    paths = {f"{e['method']} {e['path']}" for e in notify["endpoints"]}
    assert "POST /notify/send-email" in paths
    assert all(e["path"].startswith("/notify/") for e in notify["endpoints"])


def test_operator_modules_are_marked_system(described):
    _, answer = described
    system = {m["name"]: m["system"] for m in answer["modules"]}
    assert system["auth"] is False and system["notifications"] is False
    assert system["admin"] is True and system["scheduler"] is True


def test_login_route_names_its_operation(described):
    _, answer = described
    auth = next(m for m in answer["modules"] if m["name"] == "auth")
    login = next(e for e in auth["endpoints"] if e["path"] == "/auth/login")
    assert login["method"] == "POST" and login["operation"] == "auth.login"
    assert auth["summary"]


def test_nothing_is_written_under_the_project(described):
    root, _ = described
    assert sorted(p.name for p in root.iterdir()) == ["kirak.json", "models"]


def test_integrations_builds_without_its_keyring(tmp_path):
    """The integrations module refuses to start without KIRAK_AUTH_ENCRYPTION_KEYS: describe_project fills a
    throwaway key in the format Core checks."""
    root = _project(tmp_path, {"modules": ["integrations"]})
    names = [m["name"] for m in _describe(root)["modules"]]
    assert "integrations" in names


def test_an_invalid_kirak_json_fails(tmp_path):
    root = _project(tmp_path, {"modules": ["no_such_module"]})
    env = {k: v for k, v in os.environ.items() if not k.startswith("KIRAK_")}
    done = subprocess.run([sys.executable, "-c", SCRIPT, str(root)], capture_output=True, text=True,
                          env=env, timeout=120)
    assert done.returncode != 0


def test_a_body_route_carries_its_request_schema(described):
    _, answer = described
    auth = next(m for m in answer["modules"] if m["name"] == "auth")
    login = next(e for e in auth["endpoints"] if e["path"] == "/auth/login")
    assert set(login["request_schema"]["required"]) == {"email", "password"}
    assert "$ref" not in json.dumps(login["request_schema"])
    me = next(e for e in auth["endpoints"] if e["path"] == "/auth/me")
    assert me["request_schema"] is None


def test_an_operation_route_carries_its_answer_schema(described):
    _, answer = described
    auth = next(m for m in answer["modules"] if m["name"] == "auth")
    me = next(e for e in auth["endpoints"] if e["path"] == "/auth/me")
    data = me["response_schema"]["properties"]["data"]
    assert data["properties"]["user_id"]["examples"] == [42]
    assert me["response_schema"]["required"] == ["statusCode", "status", "message", "data"]


def test_a_route_without_an_operation_carries_the_answer_it_declares(described):
    _, answer = described
    admin = next(m for m in answer["modules"] if m["name"] == "admin")
    reset = next(e for e in admin["endpoints"] if e["method"] == "DELETE")
    assert reset["response_schema"]["properties"]["data"]["required"] == ["key", "reset"]


def test_crud_lists_only_the_operations_each_model_has(described):
    _, answer = described
    crud = answer["crud"]
    posts = next(m for m in crud["models"] if m["name"] == "posts")
    operations = {e["operation"] for e in posts["endpoints"]}
    # no soft_delete and no searchable field: no delete, restore or search route
    assert operations == {"fetch", "count", "exists", "create", "update", "upsert", "destroy"}
    assert crud["graphql"]["path"].endswith("/graphql")


def test_a_crud_route_carries_its_parameters_and_body(described):
    _, answer = described
    posts = next(m for m in answer["crud"]["models"] if m["name"] == "posts")
    fetch = next(e for e in posts["endpoints"] if e["operation"] == "fetch" and e["method"] == "GET")
    limit = next(p for p in fetch["parameters"] if p["name"] == "limit")
    assert limit == {"name": "limit", "in": "query", "required": False, "description": "Records per page.",
                     "schema": {"type": "integer", "default": 10}}
    assert "title" in fetch["query_params"]
    create = next(e for e in posts["endpoints"] if e["operation"] == "create")
    assert create["content_type"] == "application/json"
    record = create["request_schema"]["properties"]["data"]["oneOf"][0]
    assert record["properties"]["title"]["type"] == "string"


def test_project_routes_mcp_servers_and_instance_names(tmp_path):
    root = _project(tmp_path, {
        "modules": ["notifications", "mcp"],
        "notifications": {"email": {"default_provider": "mail", "providers": {"mail": {"type": "sendgrid"}}}},
    })
    (root / "mcp").mkdir()
    (root / "mcp" / "support.json").write_text(json.dumps({
        "name": "support", "description": "Post lookups", "access": "User",
        "tools": {"posts_fetch": {"operation": "posts.fetch"}}}), encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "routes.py").write_text(
        "from fastapi import APIRouter\n"
        "def register(kirak):\n"
        "    router = APIRouter(prefix='/shop')\n"
        "    @router.post('/checkout')\n"
        "    async def checkout(body: dict): ...\n"
        "    kirak.app.include_router(router)\n", encoding="utf-8")
    answer = _describe(root)

    assert [(r["method"], r["path"], r["body"]) for r in answer["custom"]["routes"]] == [
        ("POST", "/shop/checkout", "json")]
    server = answer["mcp_servers"][0]
    assert (server["name"], server["path"], server["tools"]) == ("support", "/mcp/support/", ["posts_fetch"])
    notify = next(m for m in answer["modules"] if m["name"] == "notifications")
    email = next(e for e in notify["endpoints"] if e["path"].endswith("/send-email"))
    assert email["request_schema"]["properties"]["provider"]["enum"] == ["mail"]
