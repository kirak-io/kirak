# SPDX-License-Identifier: Apache-2.0
"""MCP servers from mcp/*.json, driven by the MCP SDK's own client over Streamable HTTP."""
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp.server.mcpserver")

from kirak.auth.utils.api_key import generate_api_key  # noqa: E402
from kirak.core.context import get_user_context  # noqa: E402
from tests.test_mcp.conftest import ADMIN, SUPPORT, USER, as_caller, mcp_client, post, running  # noqa: E402


SECRET = "k" * 40  # make_app's KIRAK_AUTH_JWT_SECRET_KEY
API_KEY = generate_api_key()[0]
ORDER_ARGS = {"data": {"email": "a@b.c"}}


def confirm_state(caller=USER, secret=SECRET, issued_at=None):
    from kirak.mcp import confirmation
    return confirmation.state_for("orders_create", ORDER_ARGS, caller, secret, issued_at)


def _order_tool():
    from mcp import types
    from kirak.mcp.tools import ServerTool
    schema = {"type": "object", "properties": {"data": {"type": "object"}}}
    definition = types.Tool(name="orders_create", description="Create an order.", inputSchema=schema)
    return ServerTool(definition=definition, requires_confirmation=True, ref="orders.create")


def _decide(state, args=ORDER_ARGS, caller=USER):
    from mcp import types
    from kirak.mcp import confirmation
    params = types.CallToolRequestParams(name="orders_create", arguments={}, request_state=state,
                                         input_responses={"confirm": types.ElicitResult(action="accept")})
    return confirmation.decision(params, "orders_create", args, caller, SECRET)


def _fake_fetch(kirak, calls):
    async def fetch(model, where=None, **options):
        params = {**(where or {}), **options}
        calls.append((model, params, get_user_context()))
        return {"statusCode": 200, "status": "success", "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "total": 5}], "pagination": {"page": 1}}
    kirak.fetch = fetch


class TestTools:
    async def test_lists_the_declared_tools_with_schemas_and_hints(self, make_app):
        kirak, app = await make_app()
        async with running(kirak), mcp_client(app) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert client.instructions == "Look up the order first."
        assert set(tools) == {"orders_fetch", "orders_create", "wipe_orders", "auth_list_api_keys"}
        fetch = tools["orders_fetch"]
        assert fetch.description == "Fetch orders records."
        assert fetch.annotations.read_only_hint is True and fetch.annotations.destructive_hint is False
        assert fetch.input_schema["properties"]["where"]["properties"]["status"]["enum"] == ["open", "paid"]
        assert "limit" in fetch.input_schema["properties"]
        assert tools["wipe_orders"].annotations.destructive_hint is True
        create = tools["orders_create"].input_schema
        assert create["required"] == ["data"]
        keys = tools["auth_list_api_keys"]
        assert keys.description.startswith("The signed-in user's API keys")
        assert keys.input_schema["properties"]["user_id"]["type"] == "string"

    async def test_output_schemas_where_the_shape_is_fixed(self, make_app):
        from jsonschema import Draft7Validator

        kirak, app = await make_app(servers=[{**SUPPORT, "tools": {
            "orders_fetch": {"operation": "orders.fetch"}, "orders_exists": {"operation": "orders.exists"}, "orders_update": {"operation": "orders.update"}, "auth_list_api_keys": {"operation": "auth.list_api_keys"},
        }}])
        async with running(kirak), mcp_client(app) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        fetch = tools["orders_fetch"].output_schema
        Draft7Validator.check_schema(fetch)
        assert fetch["required"] == ["data"]
        assert set(fetch["properties"]["data"]["items"]["properties"]) >= {"id", "email", "total", "status"}
        record = fetch["properties"]["data"]["items"]["properties"]
        assert record["id"]["type"] == "string"  # the key is never null
        assert record["total"]["type"] == ["integer", "null"]
        assert record["email"]["type"] == ["string", "null"]
        assert record["created_at"]["type"] == ["string", "null"]
        Draft7Validator(fetch).validate({"data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "total": None, "email": "a@b.c"}]})
        assert tools["orders_exists"].output_schema["properties"]["data"]["properties"]["exists"]["type"] == "boolean"
        assert tools["orders_update"].output_schema is None
        keys = tools["auth_list_api_keys"].output_schema["properties"]["data"]
        assert keys["type"] == "array" and "api_key" not in keys["items"]["properties"]

    async def test_a_model_tool_runs_as_the_caller(self, make_app, monkeypatch):
        kirak, app = await make_app()
        calls = []
        _fake_fetch(kirak, calls)
        as_caller(monkeypatch, {"data": USER, "status_code": 200})
        async with running(kirak), mcp_client(app) as client:
            result = await client.call_tool("orders_fetch", {"where": {"status": "open", "total__gte": 3}, "limit": 2})
        assert result.is_error is False
        # The REST answer as it is (same shape as the API)
        assert result.structured_content == {"statusCode": 200, "status": "success",
                                             "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "total": 5}], "pagination": {"page": 1}}
        assert calls == [("orders", {"status": "open", "total__gte": 3, "limit": 2}, USER)]

    async def test_a_module_tool_runs_the_module_operation(self, make_app, monkeypatch):
        kirak, app = await make_app()
        seen = []

        async def list_api_keys(params=None):
            seen.append((params, get_user_context()))
            return {"statusCode": 200, "status": "success", "data": []}

        monkeypatch.setattr(kirak.auth, "list_api_keys", list_api_keys)
        as_caller(monkeypatch, ADMIN)
        async with running(kirak), mcp_client(app) as client:
            result = await client.call_tool("auth_list_api_keys", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"})
        assert result.structured_content == {"statusCode": 200, "status": "success", "data": []}
        assert seen == [({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}, ADMIN)]

    async def test_arguments_are_checked_against_the_schema(self, make_app):
        kirak, app = await make_app()
        calls = []
        _fake_fetch(kirak, calls)
        async with running(kirak), mcp_client(app) as client:
            unknown = await client.call_tool("orders_fetch", {"nope": 1})
            wrong = await client.call_tool("orders_fetch", {"where": {"status": "shipped"}})
        assert unknown.is_error and unknown.structured_content["error"] == "INVALID_ARGUMENTS"
        assert "unknown argument(s) 'nope'" in unknown.structured_content["message"]
        assert wrong.is_error and "status" in wrong.structured_content["message"]
        assert calls == []

    async def test_a_tool_needing_confirmation_runs_once_the_person_accepts(self, make_app):
        kirak, app = await make_app()
        created = []

        async def create(model, data, **options):
            params = {"data": data, **options}
            created.append(params)
            return {"status": "success", "data": {"id": 9}}

        kirak.create = create
        async with running(kirak), mcp_client(app, answer=True) as client:
            result = await client.call_tool("orders_create", {"data": {"email": "a@b.c"}})
        assert result.is_error is False and result.structured_content == {"status": "success", "data": {"id": 9}}
        assert created == [{"data": {"email": "a@b.c"}}]
        assert len(client.asked) == 1 and "orders_create" in client.asked[0] and "a@b.c" in client.asked[0]

    async def test_a_declined_confirmation_does_not_run(self, make_app):
        kirak, app = await make_app()
        created = []

        async def create(model, data, **options):
            params = {"data": data, **options}
            created.append(params)
            return {"status": "success", "data": {}}

        kirak.create = create
        async with running(kirak), mcp_client(app, answer=False) as client:
            result = await client.call_tool("orders_create", {"data": {"email": "a@b.c"}})
        assert result.is_error and result.structured_content["error"] == "CONFIRMATION_DECLINED"
        assert created == []

    async def test_a_client_that_cannot_ask_never_runs_it(self, make_app):
        kirak, app = await make_app()
        created = []

        async def create(model, data, **options):
            params = {"data": data, **options}
            created.append(params)
            return {"status": "success", "data": {}}

        kirak.create = create
        async with running(kirak), mcp_client(app) as client:
            try:
                result = await client.call_tool("orders_create", {"data": {"email": "a@b.c"}})
            except Exception:
                result = None
        assert result is None or result.is_error
        assert created == []

    async def test_an_approval_is_used_once(self, make_app):
        """One approval runs one call. The same accepted answer, sent again, is refused."""
        from types import SimpleNamespace
        from mcp import types
        from kirak.mcp import confirmation, server

        kirak, _ = await make_app()
        ctx = SimpleNamespace(protocol_version=confirmation.MULTI_ROUND_TRIP_PROTOCOL)
        tool = _order_tool()
        params = types.CallToolRequestParams(
            name="orders_create", arguments=ORDER_ARGS, request_state=confirm_state(),
            input_responses={"confirm": types.ElicitResult(action="accept", content={})})

        refused, outcome = await server._confirmation_gate(kirak, ctx, params, tool, ORDER_ARGS, USER, SECRET)
        assert refused is None and outcome == confirmation.ACCEPTED
        refused, outcome = await server._confirmation_gate(kirak, ctx, params, tool, ORDER_ARGS, USER, SECRET)
        assert refused.is_error and refused.structured_content["error"] == "CONFIRMATION_USED"
        assert outcome == confirmation.USED

    async def test_an_unavailable_store_refuses_the_call_with_503(self, make_app, monkeypatch):
        """The approval cannot be recorded as used, so the call does not run."""
        kirak, app = await make_app()
        created = []

        async def create(model, data, **options):
            created.append(data)
            return {"status": "success", "data": {}}

        class DownStore:
            async def add_if_absent(self, jti, expires_at):
                raise ConnectionError("Redis is unreachable")

        kirak.create = create
        monkeypatch.setattr("kirak.auth.utils.token_blacklist.blacklist_backend", lambda kirak: DownStore())
        async with running(kirak), mcp_client(app, answer=True) as client:
            result = await client.call_tool("orders_create", {"data": {"email": "a@b.c"}})
        assert result.is_error and result.structured_content["statusCode"] == 503
        assert result.structured_content["error"] == "CONFIRMATION_UNAVAILABLE"
        assert created == []

    async def test_invalid_arguments_are_refused_before_anyone_is_asked(self, make_app):
        kirak, app = await make_app()
        async with running(kirak), mcp_client(app, answer=True) as client:
            result = await client.call_tool("orders_create", {"data": {"id": 3}})
        assert result.is_error and result.structured_content["error"] == "INVALID_ARGUMENTS"
        assert client.asked == []

    def test_accept_alone_approves(self):
        """The form had a required "Run it" checkbox, so Accept stayed disabled until it
        was ticked. It has no fields now: Accept approves, Decline and Cancel refuse."""
        from mcp import types
        from kirak.mcp import confirmation

        form = confirmation.ask("orders_create", "Create an order.", ORDER_ARGS, USER, SECRET)
        schema = form.input_requests[confirmation.CONFIRM].params.requested_schema
        assert schema == {"type": "object", "properties": {}}

        def answer(result):
            params = types.CallToolRequestParams(name="orders_create", arguments={}, request_state=form.request_state,
                                                 input_responses={"confirm": result})
            return confirmation.decision(params, "orders_create", ORDER_ARGS, USER, SECRET)

        assert answer(types.ElicitResult(action="accept")) is True
        assert answer(types.ElicitResult(action="accept", content={})) is True
        assert answer(types.ElicitResult(action="decline")) is False
        assert answer(types.ElicitResult(action="cancel")) is False

    def test_an_answer_is_bound_to_the_same_arguments(self):
        assert _decide(confirm_state(), args=ORDER_ARGS) is True
        assert _decide(confirm_state(), args={"data": {"email": "x@y.z"}}) is None
        from kirak.mcp import confirmation
        assert confirmation.can_ask("2026-07-28") and not confirmation.can_ask("2025-11-25")

    def test_an_answer_is_bound_to_the_caller(self):
        """Another caller cannot use an approval given to this one."""
        assert _decide(confirm_state(), caller=ADMIN) is None
        assert _decide(confirm_state(caller={"role": "guest"}), caller={"role": "guest"}) is True

    def test_a_state_not_signed_with_the_secret_does_not_approve(self):
        """The old unsigned state could be computed by anyone, skipping the form."""
        assert _decide(confirm_state(secret="x" * 40)) is None
        assert _decide("kirak-confirm-v2:not-a-state") is None
        assert _decide(None) is None

    def test_an_approval_expires(self):
        """An approval cannot be replayed after CONFIRMATION_TTL_SECONDS."""
        import time
        from kirak.mcp import confirmation

        now = int(time.time())
        assert _decide(confirm_state(issued_at=now - confirmation.CONFIRMATION_TTL_SECONDS + 5)) is True
        assert _decide(confirm_state(issued_at=now - confirmation.CONFIRMATION_TTL_SECONDS - 5)) is None
        assert _decide(confirm_state(issued_at=now + confirmation.CLOCK_SKEW_SECONDS + 5)) is None

    async def test_kirak_errors_come_back_as_tool_errors(self, make_app):
        from kirak.core.exceptions import PermissionDenied

        kirak, app = await make_app()

        async def fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            raise PermissionDenied("Not allowed")

        kirak.fetch = fetch
        async with running(kirak), mcp_client(app) as client:
            result = await client.call_tool("orders_fetch", {})
            missing = await client.call_tool("no_such_tool", {})
        # The REST error envelope, with the error's own status
        assert result.is_error and result.structured_content == {
            "statusCode": 403, "status": "error", "error": "PERMISSION_DENIED", "message": "Not allowed", "data": None}
        assert missing.is_error and missing.structured_content == {
            "statusCode": 404, "status": "error", "error": "UNKNOWN_TOOL",
            "message": "No tool 'no_such_tool' on this server", "data": None}


class TestAdmission:
    async def test_a_host_outside_base_url_is_refused(self, make_app):
        manifest = {"database": {"name": "x"}, "modules": ["mcp"], "base_url": "https://api.example.com"}
        kirak, app = await make_app(manifest=manifest)  # a Guest server
        async with running(kirak):
            refused = await post(app, headers={"host": "evil.example"})
            admitted = await post(app, headers={"host": "api.example.com"})
        assert refused.status_code == 400
        assert admitted.status_code == 200

    async def test_mcp_allowed_hosts_replaces_the_base_url_host(self, make_app):
        manifest = {"database": {"name": "x"}, "modules": ["mcp"], "base_url": "https://api.example.com",
                    "mcp": {"allowed_hosts": ["mcp.example.com"]}}
        kirak, app = await make_app(manifest=manifest)  # a Guest server
        async with running(kirak):
            base_host = await post(app, headers={"host": "api.example.com"})
            listed = await post(app, headers={"host": "mcp.example.com"})
        assert base_host.status_code == 400
        assert listed.status_code == 200

    async def test_a_user_server_needs_a_credential(self, make_app):
        kirak, app = await make_app(servers=[{**SUPPORT, "access": "User"}])
        async with running(kirak):
            response = await post(app)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json()["error"] == "MISSING_TOKEN"

    async def test_an_invalid_credential_is_401_not_guest(self, make_app):
        kirak, app = await make_app()  # a Guest server
        async with running(kirak):
            response = await post(app, headers={"authorization": "Bearer not-a-jwt"})
        assert response.status_code == 401

    async def test_the_access_level_is_enforced(self, make_app, monkeypatch):
        kirak, app = await make_app(servers=[{**SUPPORT, "access": "Admin"}])
        async with running(kirak):
            as_caller(monkeypatch, USER)
            response = await post(app)
            as_caller(monkeypatch, ADMIN)
            admitted = await post(app)
        assert response.status_code == 403 and response.json()["message"] == "Admin role required"
        assert admitted.status_code == 200

    async def test_an_inactive_account_is_refused(self, make_app, monkeypatch):
        kirak, app = await make_app(servers=[{**SUPPORT, "access": "User"}])
        as_caller(monkeypatch, {**USER, "is_active": False})
        async with running(kirak):
            assert (await post(app)).status_code == 403

    async def test_an_api_key_is_accepted_as_a_bearer_token(self, make_app, monkeypatch):
        """Hosted MCP clients can only send Authorization: Bearer; a kirak_ key there is an API key."""
        kirak, app = await make_app(servers=[{**SUPPORT, "access": "User"}])
        lookup = AsyncMock(return_value={**USER, "status_code": 200})
        monkeypatch.setattr("kirak.auth.operations.get_current_user._get_current_user_by_api_key", lookup)
        async with running(kirak):
            response = await post(app, headers={"authorization": f"Bearer {API_KEY}"})
        assert response.status_code == 200
        assert lookup.await_args.args[1] == API_KEY

    async def test_a_scoped_api_key_works_only_on_its_servers(self, make_app, monkeypatch):
        """A key with scopes ["mcp:support"] opens that server, not another one."""
        admin = {"name": "admin", "description": "Admin tools", "access": "User", "tools": {"orders_destroy": {"operation": "orders.destroy"}}}
        kirak, app = await make_app(servers=[{**SUPPORT, "access": "User"}, admin])
        lookup = AsyncMock(return_value={**USER, "api_key_scopes": ["mcp:support"], "status_code": 200})
        monkeypatch.setattr("kirak.auth.operations.get_current_user._get_current_user_by_api_key", lookup)
        key = {"authorization": f"Bearer {API_KEY}"}
        async with running(kirak):
            own = await post(app, "/mcp/support/", headers=key)
            other = await post(app, "/mcp/admin/", headers=key)
        assert own.status_code == 200
        assert other.status_code == 403 and other.json()["error"] == "PERMISSION_DENIED"
        assert other.json()["message"] == "This API key is limited to MCP servers: support"

    async def test_a_server_with_roles_admits_only_them(self, make_app, monkeypatch):
        """Roles narrows who may connect, after access."""
        kirak, app = await make_app(servers=[{**SUPPORT, "access": "User", "roles": ["support", "admin"]}])
        async with running(kirak):
            as_caller(monkeypatch, USER)
            refused = await post(app)
            as_caller(monkeypatch, {"role": "support", "user_id": 3})
            admitted = await post(app)
            as_caller(monkeypatch, ADMIN)
            admin = await post(app)
        assert refused.status_code == 403
        assert refused.json()["message"] == "MCP server 'support' is for roles: support, admin"
        assert admitted.status_code == 200 and admin.status_code == 200

    async def test_the_rate_limit_is_per_caller(self, make_app, monkeypatch):
        from starlette.responses import JSONResponse

        kirak, app = await make_app(servers=[{**SUPPORT, "rate_limit_per_minute": 5}])
        as_caller(monkeypatch, USER)
        keys = []

        async def limiter(key, max_requests, window_seconds, db=None, logger=None):
            keys.append((key, max_requests, window_seconds))
            return JSONResponse({"error": "RATE_LIMITED"}, status_code=429), {}

        monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", limiter)
        async with running(kirak):
            response = await post(app)
        assert response.status_code == 429
        assert keys == [("mcp:support:user:7", 5, 60)]

    @pytest.mark.parametrize("cors, origin, status", [
        ({}, None, 200),                                                    # not a browser
        ({}, "https://evil.example", 403),                                  # e.g. a DNS rebinding page
        ({}, "https://api.example.com", 200),                               # base_url's own origin
        ({"origins": ["https://app.example.com/"]}, "https://app.example.com", 200),
        ({"allow_origin_regex": r"https://.*\.example\.com"}, "https://admin.example.com", 200),
        ({"allow_origin_regex": r"https://.*\.example\.com"}, "https://example.com.evil.io", 403),
        ({"enabled": False, "origins": ["https://app.example.com"]}, "https://app.example.com", 403),
    ])
    async def test_a_browser_origin_must_be_base_url_or_a_cors_origin(self, make_app, cors, origin, status):
        manifest = {"database": {"name": "x"}, "modules": ["mcp"], "base_url": "https://api.example.com",
                    "cors": cors}
        kirak, app = await make_app(manifest=manifest)  # a Guest server
        async with running(kirak):
            response = await post(app, headers={"host": "api.example.com", **({"origin": origin} if origin else {})})
        assert response.status_code == status
        if status == 403:
            assert response.json()["error"] == "PERMISSION_DENIED"

    async def test_a_model_tool_counts_against_the_models_rate_limit(self, make_app, monkeypatch):
        """models.json rate_limit (here the kirak.json default, per IP) applied to REST only."""
        from starlette.responses import JSONResponse

        kirak, app = await make_app()
        keys, fetched = [], []

        async def limiter(key, max_requests, window_seconds, db=None, logger=None):
            keys.append(key)
            if key.startswith("crud:"):
                return JSONResponse({"statusCode": 429, "status": "error", "error": "RATE_LIMIT_EXCEEDED",
                                     "message": "Too many requests. Please try again later.", "data": None},
                                    status_code=429), {}
            return None, {}

        async def fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            fetched.append(model)
            return {"statusCode": 200, "status": "success", "data": []}

        monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", limiter)
        kirak.fetch = fetch
        async with running(kirak), mcp_client(app) as client:
            result = await client.call_tool("orders_fetch", {})
        assert result.is_error and result.structured_content["error"] == "RATE_LIMIT_EXCEEDED"
        assert fetched == []
        assert "crud:orders:fetch:ip:127.0.0.1" in keys

    async def test_a_guest_is_limited_by_ip(self, make_app, monkeypatch):
        kirak, app = await make_app()
        keys = []

        async def limiter(key, max_requests, window_seconds, db=None, logger=None):
            keys.append(key)
            return None, {}

        monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", limiter)
        async with running(kirak):
            assert (await post(app)).status_code == 200
        assert keys[0].startswith("mcp:support:ip:")


class TestMounting:
    async def test_routes_module_prefixes_moves_every_server(self, make_app):
        """The mcp prefix is configurable like every other module's."""
        from kirak.docs.surface import build_api_surface

        manifest = {"database": {"name": "x"}, "modules": ["mcp"], "routes": {"module_prefixes": {"mcp": "/agents"}}}
        kirak, app = await make_app(manifest=manifest)
        async with running(kirak):
            moved = await post(app, "/agents/support/")
            old = await post(app, "/mcp/support/")
        assert moved.status_code == 200 and old.status_code != 200
        assert [s.path for s in build_api_surface(kirak, app).mcp_servers] == ["/agents/support/"]

    def test_an_agent_toolset_url_follows_the_prefix(self):
        from types import SimpleNamespace
        from kirak.ai.kirak_agent import _resolve_toolset_url
        from kirak.core.manifest import RoutesManifest

        def manifest(prefixes):
            return SimpleNamespace(manifest=SimpleNamespace(base_url="https://api.example.com",
                                                            routes=RoutesManifest(module_prefixes=prefixes)))
        assert _resolve_toolset_url("support", manifest({})) == "https://api.example.com/mcp/support/"
        assert _resolve_toolset_url("support", manifest({"mcp": "/agents"})) == "https://api.example.com/agents/support/"

    async def test_with_and_without_the_trailing_slash_and_404_otherwise(self, make_app):
        kirak, app = await make_app()
        async with running(kirak):
            assert (await post(app, "/mcp/support")).status_code == 200
            assert (await post(app, "/mcp/support/")).status_code == 200
            missing = await post(app, "/mcp/nope/")
            deeper = await post(app, "/mcp/support/x")
        assert missing.status_code == 404 and missing.json()["error"] == "NOT_FOUND"
        assert deeper.status_code == 404

    async def test_several_servers_each_on_its_own_path(self, make_app, monkeypatch):
        admin = {"name": "admin", "description": "Admin tools", "access": "Admin",
                 "tools": {"orders_destroy": {"operation": "orders.destroy"}}}
        kirak, app = await make_app(servers=[SUPPORT, admin])
        as_caller(monkeypatch, ADMIN)
        async with running(kirak):
            async with mcp_client(app, "/mcp/admin/") as client:
                names = [t.name for t in (await client.list_tools()).tools]
        assert names == ["orders_destroy"]

    async def test_start_and_stop_are_idempotent(self, make_app):
        kirak, app = await make_app()
        await kirak.mcp.start()
        await kirak.mcp.start()
        await kirak.mcp.stop()
        await kirak.mcp.stop()


class TestStartup:
    async def test_an_invalid_server_file_stops_startup(self, make_app):
        from kirak.core.exceptions import ConfigurationError

        with pytest.raises(ConfigurationError, match="neither a model nor a module"):
            await make_app(servers=[{**SUPPORT, "tools": {"customers_fetch": {"operation": "customers.fetch"}}}])

    async def test_schema_errors_duplicate_keys_and_names_are_reported(self, make_app):
        from kirak.core.exceptions import ConfigurationError

        with pytest.raises(ConfigurationError) as raised:
            await make_app(servers=[
                {"name": "Bad", "description": "x"},
                '{"name": "dup", "description": "x", "tools": {"orders_fetch": {"operation": "orders.fetch"}, "orders_fetch": {"operation": "orders.fetch"}}}',
                SUPPORT, {**SUPPORT, "description": "again"},
            ])
        message = str(raised.value)
        assert "'name' must be lowercase" in message
        assert "duplicate key 'orders_fetch'" in message
        assert "MCP server 'support' is also declared in" in message

    async def test_a_module_that_is_not_enabled_is_reported(self, make_app):
        from kirak.core.exceptions import ConfigurationError

        with pytest.raises(ConfigurationError, match="module 'payments' is not enabled"):
            await make_app(servers=[{**SUPPORT, "tools": {"payments_refund_payment": {"operation": "payments.refund_payment"}}}])


class TestMonitoring:
    async def test_each_call_is_recorded_when_monitoring_is_on(self, make_app, monkeypatch):
        kirak, app = await make_app()
        records = []
        kirak.__dict__["_module_monitoring"] = type("FakeMonitoring", (), {
            "enqueue_mcp_call": staticmethod(records.append),
        })()
        kirak.enabled_modules = ["mcp", "monitoring"]
        _fake_fetch(kirak, [])
        as_caller(monkeypatch, USER)

        async def create(model, data, **options):
            params = {"data": data, **options}
            return {"status": "success", "data": {}}

        kirak.create = create
        async with running(kirak), mcp_client(app, answer=True) as client:
            await client.call_tool("orders_fetch", {})
            await client.call_tool("orders_fetch", {"nope": 1})
            await client.call_tool("orders_create", {"data": {"email": "a@b.c"}})
        rows = [(r["tool"], r["status"], r["error_code"], r["confirmation"]) for r in records]
        assert rows == [
            ("orders_fetch", "ok", None, "not_needed"),
            ("orders_fetch", "error", "INVALID_ARGUMENTS", "not_needed"),
            ("orders_create", "asked", None, "asked"),
            ("orders_create", "ok", None, "accepted"),
        ]
        assert all(r["server"] == "support" and r["user_id"] == "7" and r["kind"] == "operation" for r in records)
        assert records[0]["ref"] == "orders.fetch" and records[0]["duration_ms"] >= 0

    async def test_nothing_is_recorded_without_the_monitoring_module(self, make_app):
        kirak, app = await make_app()
        records = []
        kirak.__dict__["_module_monitoring"] = type("FakeMonitoring", (), {
            "enqueue_mcp_call": staticmethod(records.append),
        })()
        _fake_fetch(kirak, [])
        async with running(kirak), mcp_client(app) as client:
            await client.call_tool("orders_fetch", {})
        assert records == []


class TestDocs:
    async def test_docs_list_the_servers_and_their_tools(self, make_app):
        from kirak.docs.markdown import render_markdown
        from kirak.docs.surface import build_api_surface

        def setup(kirak):
            @kirak.mcp("support").tool
            async def order_summary(order_id: int) -> dict:
                """One order."""
                return {}

        kirak, app = await make_app(setup=setup)
        doc = render_markdown(build_api_surface(kirak, app), kirak)
        assert "- MCP servers (for MCP clients, not plain HTTP calls): `/mcp/support/`" in doc
        assert "### mcp" in doc
        assert ("- `/mcp/support/` -- Order lookups for the support team (access: Guest; tools: `orders_fetch`, "
                "`orders_create`, `wipe_orders`, `auth_list_api_keys`, `order_summary`)") in doc

    async def test_docs_leave_them_out_without_the_module(self, make_app):
        from kirak.docs.surface import build_api_surface

        kirak, app = await make_app()
        kirak.enabled_modules = []
        assert build_api_surface(kirak, app).mcp_servers == []


def test_a_non_ascii_signature_is_refused_not_raised():
    head, _, _ = confirm_state().rpartition(".")

    assert _decide(head + ".café") is _decide(head + ".cafe") is None
