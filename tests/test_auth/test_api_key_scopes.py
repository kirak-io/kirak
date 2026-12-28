# SPDX-License-Identifier: Apache-2.0
"""An API key with scopes works only on the MCP servers it names."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.auth.utils.api_key import generate_api_key
from kirak.auth.utils.api_key_scopes import MCP_SERVER_STATE_KEY, requested_scopes, scope_denial, stored_scopes
from kirak.core.exceptions import AuthenticationError, PermissionDenied, ValidationError

SCOPED = {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "role": "user", "api_key_scopes": ["mcp:support"], "token": None, "status_code": 200}


def _request(server=None):
    state = SimpleNamespace(**({MCP_SERVER_STATE_KEY: server} if server else {}))
    headers = {"authorization": f"Bearer {generate_api_key()[0]}"}
    return SimpleNamespace(headers=SimpleNamespace(get=lambda k, d="": headers.get(k, d)), cookies={}, state=state)


class TestScopeRules:
    @pytest.mark.parametrize("value, expected", [
        (None, None), ([], None), (["mcp:support"], ["mcp:support"]),
        (["mcp:support", "mcp:orders", "mcp:support"], ["mcp:support", "mcp:orders"]),
    ])
    def test_requested(self, value, expected):
        assert requested_scopes(value) == expected

    @pytest.mark.parametrize("value", ["mcp:support", ["support"], ["mcp:Support"], ["rest"], [1], ["mcp:"]])
    def test_invalid_requested(self, value):
        with pytest.raises(ValidationError) as ei:
            requested_scopes(value)
        assert ei.value.details["field"] == "scopes"

    @pytest.mark.parametrize("value, expected", [
        (["mcp:a"], ["mcp:a"]), ('["mcp:a"]', ["mcp:a"]), (None, []), ("not json", []), ({"a": 1}, []),
    ])
    def test_stored(self, value, expected):
        assert stored_scopes(value) == expected

    def test_denial(self):
        assert scope_denial([], _request()) is None
        assert scope_denial(["mcp:support"], _request("support")) is None
        assert scope_denial(["mcp:support"], _request("admin")) == "This API key is limited to MCP servers: support"
        assert scope_denial(["mcp:support", "mcp:orders"], _request()) == \
            "This API key is limited to MCP servers: support, orders"


class TestAuthDependency:
    async def _resolve(self, request, user=SCOPED):
        from kirak.auth.operations.get_current_user import get_auth_dependency
        auth = MagicMock()
        with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key", AsyncMock(return_value=user)):
            return await get_auth_dependency(auth)(None, request)

    async def test_a_scoped_key_is_refused_outside_its_servers(self):
        with pytest.raises(PermissionDenied, match="limited to MCP servers: support"):
            await self._resolve(_request())                 # a REST route
        with pytest.raises(PermissionDenied):
            await self._resolve(_request("admin"))          # another MCP server

    async def test_a_scoped_key_works_on_its_server(self):
        assert (await self._resolve(_request("support")))["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"

    async def test_a_key_without_scopes_works_everywhere(self):
        assert (await self._resolve(_request(), {**SCOPED, "api_key_scopes": []}))["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"


class TestStoredWithTheKey:
    async def test_create_stores_and_returns_the_scopes(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = MagicMock()
        auth.kirak.create = AsyncMock(return_value={"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009"}})
        params = {"scopes": ["mcp:support"], "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}
        result = await _create_api_key(auth, "auth", params, {})
        assert auth.kirak.create.call_args[0][1]["scopes"] == ["mcp:support"]
        assert result["data"]["scopes"] == ["mcp:support"]

    async def test_create_refuses_bad_scopes_before_insert(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = MagicMock()
        auth.kirak.create = AsyncMock()
        with pytest.raises(ValidationError):
            await _create_api_key(auth, "auth", {"scopes": ["support"], "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}}, {})
        auth.kirak.create.assert_not_called()

    async def test_list_shows_them(self):
        from kirak.auth.operations.list_api_keys import _list_api_keys
        auth = MagicMock()
        auth.kirak.fetch = AsyncMock(return_value={"data": [
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "key_prefix": "kk_a", "scopes": '["mcp:support"]'}, {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "key_prefix": "kk_b"}]})
        result = await _list_api_keys(auth, "auth", {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})
        assert [k["scopes"] for k in result["data"]] == [["mcp:support"], None]

    async def test_lookup_carries_them_and_caches_them(self, monkeypatch):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, _, _ = generate_api_key()
        auth = MagicMock()

        async def fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            if model == "auth_tokens":
                return {"data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "expires_at": None, "scopes": ["mcp:support"], "token_hash": "h"}]}
            return {"data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "u@x.y", "role": "user"}]}

        auth.kirak.fetch = AsyncMock(side_effect=fetch)
        auth.kirak.update = AsyncMock()
        redis = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://x")
        with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=redis)):
            result = await _get_current_user_by_api_key(auth, raw)
            assert result["api_key_scopes"] == ["mcp:support"]
            cached = json.loads(redis.set.call_args[0][1])
            assert cached["scopes"] == ["mcp:support"]
            redis.get = AsyncMock(return_value=json.dumps(cached))
            assert (await _get_current_user_by_api_key(auth, raw))["api_key_scopes"] == ["mcp:support"]


# How dispatch runs Kirak's own code inside as_system(): system as current_user, not in the context
SYSTEM = {"role": "system", "user_id": None}


class TestAdminModelScopes:
    """admin:models[:<model>]: the admin data routes only, minted only by Kirak's own code."""

    MODELS = {
        "users": {"internal": True, "access": {"fetch": [{"role": "admin"}, {"role": "system"}]}},
        "auth_tokens": {"internal": True, "access": {"fetch": [{"role": "system"}]}},
        "orders": {"access": {"fetch": [{"role": "*"}]}},
    }
    ADMIN_ID = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"

    @pytest.mark.parametrize("value", [["admin:models"], ["admin:models:users"], ["mcp:a", "admin:models:users"]])
    def test_requested_forms(self, value):
        assert requested_scopes(value) == value

    @pytest.mark.parametrize("value", [["admin:other"], ["admin:models:"], ["admin:models:Users"], ["admin"]])
    def test_invalid_forms(self, value):
        with pytest.raises(ValidationError):
            requested_scopes(value)

    def test_denial_on_the_admin_data_routes(self):
        from kirak.auth.utils.api_key_scopes import ADMIN_MODELS_STATE_KEY
        marked = SimpleNamespace(state=SimpleNamespace(**{ADMIN_MODELS_STATE_KEY: True}))
        assert scope_denial(["admin:models"], marked) is None
        assert scope_denial(["mcp:a", "admin:models:users"], marked) is None
        assert scope_denial(["mcp:a"], marked) == "This API key is limited to MCP servers: a"
        assert scope_denial(["admin:models"], _request()) == "This API key is limited to the admin data routes"
        assert scope_denial(["mcp:a", "admin:models"], _request("a")) is None
        assert scope_denial(["mcp:a", "admin:models"], _request()) == \
            "This API key is limited to MCP servers: a; the admin data routes"

    def test_scoped_models(self):
        from kirak.auth.utils.api_key_scopes import scoped_admin_models
        assert scoped_admin_models(["admin:models"], self.MODELS) == ["users"]
        assert scoped_admin_models(["admin:models:users"], self.MODELS) == ["users"]
        assert scoped_admin_models(["mcp:a"], self.MODELS) == []

    def _auth(self, role="admin"):
        auth = MagicMock()
        auth.kirak._crud_engine.models = self.MODELS
        auth.kirak.create = AsyncMock(return_value={"data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009"}})
        auth.kirak.fetch = AsyncMock(return_value={"data": [{"id": self.ADMIN_ID, "role": role}]})
        return auth

    async def test_kirak_code_mints_one_as_system(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        from kirak.core.context import as_system
        auth = self._auth()
        with as_system():
            result = await _create_api_key(auth, "auth", {"user_id": self.ADMIN_ID, "scopes": ["admin:models"]}, SYSTEM)
        assert auth.kirak.create.call_args[0][1]["scopes"] == ["admin:models"]
        assert auth.kirak.create.call_args[0][1]["user_id"] == self.ADMIN_ID
        assert result["data"]["scopes"] == ["admin:models"]

    async def test_the_http_route_cannot_mint_one(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._auth()
        caller = {"user_id": self.ADMIN_ID, "role": "admin"}
        with pytest.raises(PermissionDenied, match="as system"):
            await _create_api_key(auth, "auth", {"scopes": ["admin:models"], "_kirak_caller": caller}, {})
        auth.kirak.create.assert_not_called()

    async def test_a_caller_preset_as_system_still_goes_through_the_route_rule(self):
        """The route always passes _kirak_caller: its presence means an HTTP caller."""
        from kirak.auth.operations.create_api_key import _create_api_key
        from kirak.core.context import as_system
        auth = self._auth()
        with as_system(), pytest.raises(PermissionDenied):
            await _create_api_key(auth, "auth", {"scopes": ["admin:models"],
                                                 "_kirak_caller": {"user_id": self.ADMIN_ID, "role": "admin"}}, SYSTEM)

    @pytest.mark.parametrize("scope", ["admin:models:auth_tokens", "admin:models:orders", "admin:models:nope"])
    async def test_only_admin_readable_internal_models_can_be_named(self, scope):
        from kirak.auth.operations.create_api_key import _create_api_key
        from kirak.core.context import as_system
        auth = self._auth()
        with as_system(), pytest.raises(ValidationError, match="internal models the admin role may fetch"):
            await _create_api_key(auth, "auth", {"user_id": self.ADMIN_ID, "scopes": [scope]}, SYSTEM)
        auth.kirak.create.assert_not_called()

    async def test_the_key_user_must_be_an_admin(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        from kirak.core.context import as_system
        auth = self._auth(role="user")
        with as_system(), pytest.raises(ValidationError, match="admin role"):
            await _create_api_key(auth, "auth", {"user_id": self.ADMIN_ID, "scopes": ["admin:models"]}, SYSTEM)

    async def test_system_must_name_the_user(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        from kirak.core.context import as_system
        with as_system(), pytest.raises(ValidationError):
            await _create_api_key(self._auth(), "auth", {"scopes": ["admin:models"]}, SYSTEM)


async def test_a_system_context_alone_is_not_a_system_mint():
    """Dispatch keeps system out of the user context; only its current_user makes a system mint."""
    from kirak.auth.operations.create_api_key import _create_api_key
    from kirak.core.context import as_system
    with as_system(), pytest.raises(AuthenticationError):
        await _create_api_key(MagicMock(), "auth", {"user_id": TestAdminModelScopes.ADMIN_ID,
                                                    "scopes": ["admin:models"]}, {})
