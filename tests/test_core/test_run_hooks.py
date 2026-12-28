# SPDX-License-Identifier: Apache-2.0
"""Tests for BaseModule.run_hooks sync/async blocking semantics and GraphQL hook firing."""
import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from kirak.core.base_module import BaseModule
from kirak.core.context import set_user_context, reset_user_context
from kirak.core.exceptions import KirakException, ValidationError
from kirak.core.operations.graphql import GraphQLQueryBuilder, MutationExecutor


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_module():
    return BaseModule(slug="test-hooks")


_MODELS = {
    "posts": {
        "table": "posts",
        "soft_delete": False,
        "access": {
            "fetch":  [{"role": "admin"}],
            "search": [{"role": "admin"}],
            "create": [{"role": "admin"}],
            "update": [{"role": "admin"}],
            "delete": [{"role": "admin"}],
        },
        "schema": {
            "id":    {"type": "integer"},
            "title": {"type": "string"},
        },
    }
}

_ADMIN = {"id": 1, "role": "admin"}


def _make_mock_kirak():
    kirak = MagicMock()
    kirak.models = _MODELS
    kirak.logger = MagicMock()
    kirak.run_hooks = AsyncMock(side_effect=lambda model, hook_type, payload, user: payload)
    return kirak


# ---------------------------------------------------------------------------
# Sync hooks are blocking
# ---------------------------------------------------------------------------

class TestSyncHooksAreBlocking:
    @pytest.mark.asyncio
    async def test_exception_propagates(self):
        module = _make_module()

        def bad_hook(payload):
            raise ValueError("sync failure")

        module.on("posts").hook("after_create")(bad_hook)
        with pytest.raises(ValueError, match="sync failure"):
            await module.run_hooks("posts", "after_create", {}, {})

    @pytest.mark.asyncio
    async def test_exception_stops_chain(self):
        module = _make_module()
        called = []

        def hook_one(payload):
            raise RuntimeError("stop")

        def hook_two(payload):
            called.append("hook_two")
            return payload

        module.on("posts").hook("after_create")(hook_one)
        module.on("posts").hook("after_create")(hook_two)
        with pytest.raises(RuntimeError):
            await module.run_hooks("posts", "after_create", {}, {})

        assert called == []

    @pytest.mark.asyncio
    async def test_pipeline_mutation_still_works(self):
        module = _make_module()

        def add_field(payload):
            return {**payload, "injected": True}

        module.on("posts").hook("before_create")(add_field)
        result = await module.run_hooks("posts", "before_create", {"title": "hi"}, {})
        assert result == {"title": "hi", "injected": True}

    @pytest.mark.asyncio
    async def test_none_return_passes_through_unchanged(self):
        module = _make_module()

        def noop(payload):
            return None

        module.on("posts").hook("before_create")(noop)
        original = {"title": "hello"}
        result = await module.run_hooks("posts", "before_create", original, {})
        assert result == original


# ---------------------------------------------------------------------------
# Async hooks are non-blocking
# ---------------------------------------------------------------------------

class TestAsyncHooksAreNonBlocking:
    @pytest.mark.asyncio
    async def test_exception_does_not_propagate(self):
        module = _make_module()

        async def bad_hook(payload):
            raise RuntimeError("async failure")

        module.on("posts").hook("after_create")(bad_hook)
        result = await module.run_hooks("posts", "after_create", {"id": 1}, {})
        assert result == {"id": 1}

    @pytest.mark.asyncio
    async def test_exception_does_not_stop_chain(self):
        module = _make_module()
        called = []

        async def hook_one(payload):
            raise RuntimeError("fail")

        async def hook_two(payload):
            called.append("hook_two")
            return payload

        module.on("posts").hook("after_create")(hook_one)
        module.on("posts").hook("after_create")(hook_two)
        await module.run_hooks("posts", "after_create", {}, {})
        assert called == ["hook_two"]

    @pytest.mark.asyncio
    async def test_timeout_does_not_propagate(self, monkeypatch):
        import asyncio
        module = _make_module()

        async def slow_hook(payload):
            await asyncio.sleep(100)
            return payload

        monkeypatch.setattr("kirak.core.base_module._hook_timeout_seconds", 0.01)
        module.on("posts").hook("after_create")(slow_hook)
        result = await module.run_hooks("posts", "after_create", {"id": 2}, {})
        assert result == {"id": 2}


# ---------------------------------------------------------------------------
# Async before_* hooks gate the operation
# ---------------------------------------------------------------------------

class TestAsyncBeforeHooksAreGatekeepers:
    @pytest.mark.asyncio
    async def test_exception_propagates_and_stops_chain(self):
        module = _make_module()
        called = []

        async def refuse(payload):
            raise ValidationError("refused")

        async def later(payload):
            called.append("later")
            return payload

        module.on("posts").hook("before_create")(refuse)
        module.on("posts").hook("before_create")(later)
        with pytest.raises(ValidationError, match="refused"):
            await module.run_hooks("posts", "before_create", {}, {})
        assert called == []

    @pytest.mark.asyncio
    async def test_timeout_refuses_with_hook_timeout(self, monkeypatch):
        module = _make_module()

        async def slow_check(payload):
            await asyncio.sleep(100)

        monkeypatch.setattr("kirak.core.base_module._hook_timeout_seconds", 0.01)
        module.on("posts").hook("before_create")(slow_check)
        with pytest.raises(KirakException) as exc:
            await module.run_hooks("posts", "before_create", {}, {})
        assert (exc.value.code, exc.value.status_code) == ("HOOK_TIMEOUT", 504)
        assert exc.value.details == {"hook": "slow_check"}

    @pytest.mark.asyncio
    async def test_propagate_errors_gates_a_hook_without_the_prefix(self, monkeypatch):
        module = _make_module()

        async def slow_cleanup(payload):
            await asyncio.sleep(100)

        monkeypatch.setattr("kirak.core.base_module._hook_timeout_seconds", 0.01)
        module.on("users").hook("purge_account")(slow_cleanup)
        with pytest.raises(KirakException) as exc:
            await module.run_hooks("users", "purge_account", {}, None, propagate_errors=True)
        assert exc.value.code == "HOOK_TIMEOUT"

    @pytest.mark.asyncio
    async def test_other_hook_types_still_log_and_skip(self):
        module = _make_module()

        async def bad(payload):
            raise RuntimeError("fail")

        module.on("posts").hook("on_create_error")(bad)
        assert await module.run_hooks("posts", "on_create_error", {"id": 3}, {}) == {"id": 3}

    @pytest.mark.asyncio
    async def test_the_operation_never_runs_after_a_refusal(self):
        ran = []

        async def operation(module, model_name, payload, current_user):
            ran.append("operation")
            return {"status": "success"}

        module = _make_module()
        module.operations = {"_create": operation}

        async def refuse(payload):
            raise ValidationError("refused")

        module.on("posts").hook("before_create")(refuse)
        token = set_user_context({"role": "admin", "id": 1})
        try:
            with pytest.raises(ValidationError):
                await module.dispatch("posts", "create", {"data": {"title": "T"}})
        finally:
            reset_user_context(token)
        assert ran == []


# ---------------------------------------------------------------------------
# Mixed sync+async chain
# ---------------------------------------------------------------------------

class TestMixedChain:
    @pytest.mark.asyncio
    async def test_async_failure_before_sync_hook_does_not_stop_sync(self):
        module = _make_module()
        called = []

        async def async_fail(payload):
            raise RuntimeError("async fail")

        def sync_hook(payload):
            called.append("sync")
            return payload

        module.on("posts").hook("after_create")(async_fail)
        module.on("posts").hook("after_create")(sync_hook)
        await module.run_hooks("posts", "after_create", {}, {})
        assert called == ["sync"]

    @pytest.mark.asyncio
    async def test_sync_failure_stops_subsequent_async(self):
        module = _make_module()
        called = []

        def sync_fail(payload):
            raise ValueError("sync stop")

        async def async_hook(payload):
            called.append("async")
            return payload

        module.on("posts").hook("after_create")(sync_fail)
        module.on("posts").hook("after_create")(async_hook)
        with pytest.raises(ValueError):
            await module.run_hooks("posts", "after_create", {}, {})
        assert called == []


# ---------------------------------------------------------------------------
# GraphQL fires CRUD hooks via MutationExecutor
# ---------------------------------------------------------------------------

class TestGraphQLMutationFiresHooks:
    @pytest.mark.asyncio
    async def test_create_fires_before_and_after_hooks(self, monkeypatch):
        hook_log = []

        async def fake_create(kirak, model_name, params, current_user, conn=None):
            return {"status": "success", "data": {"id": 42}}

        monkeypatch.setattr("kirak.core.operations.graphql._create", fake_create)

        kirak = _make_mock_kirak()

        async def track(model, hook_type, payload, user):
            hook_log.append(hook_type)
            return payload

        kirak.run_hooks = AsyncMock(side_effect=track)
        executor = MutationExecutor(kirak, _ADMIN)

        await executor.execute("create", "posts", {"input": {"title": "T"}}, [])

        assert hook_log == ["before_create", "after_create"]

    @pytest.mark.asyncio
    async def test_update_fires_before_and_after_hooks(self, monkeypatch):
        hook_log = []

        async def fake_update(kirak, model_name, params, current_user, conn=None):
            return {"status": "success", "data": {"id": 1}}

        monkeypatch.setattr("kirak.core.operations.graphql._update", fake_update)

        kirak = _make_mock_kirak()

        async def track(model, hook_type, payload, user):
            hook_log.append(hook_type)
            return payload

        kirak.run_hooks = AsyncMock(side_effect=track)
        executor = MutationExecutor(kirak, _ADMIN)

        await executor.execute("update", "posts", {"input": {"title": "U"}, "where": {"id": 1}}, [])

        assert hook_log == ["before_update", "after_update"]

    @pytest.mark.asyncio
    async def test_delete_fires_before_and_after_hooks(self, monkeypatch):
        hook_log = []

        async def fake_delete(kirak, model_name, params, current_user, conn=None):
            return {"status": "success", "data": {"deleted": 1}}

        monkeypatch.setattr("kirak.core.operations.graphql._delete", fake_delete)

        kirak = _make_mock_kirak()

        async def track(model, hook_type, payload, user):
            hook_log.append(hook_type)
            return payload

        kirak.run_hooks = AsyncMock(side_effect=track)
        executor = MutationExecutor(kirak, _ADMIN)

        await executor.execute("delete", "posts", {"ids": [1]}, [])

        assert hook_log == ["before_delete", "after_delete"]

    @pytest.mark.asyncio
    async def test_before_create_hook_can_modify_payload(self, monkeypatch):
        received = {}

        async def fake_create(kirak, model_name, params, current_user, conn=None):
            received["params"] = params
            return {"status": "success", "data": {"id": 1}}

        monkeypatch.setattr("kirak.core.operations.graphql._create", fake_create)

        kirak = _make_mock_kirak()

        async def inject_field(model, hook_type, payload, user):
            if hook_type == "before_create":
                return {**payload, "data": {**payload.get("data", {}), "injected": True}}
            return payload

        kirak.run_hooks = AsyncMock(side_effect=inject_field)
        executor = MutationExecutor(kirak, _ADMIN)

        await executor.execute("create", "posts", {"input": {"title": "T"}}, [])

        assert received["params"]["data"]["injected"] is True


# ---------------------------------------------------------------------------
# GraphQL fires CRUD hooks via _execute_simple_query
# ---------------------------------------------------------------------------

class TestGraphQLQueryFiresHooks:
    @pytest.mark.asyncio
    async def test_fetch_fires_before_and_after_hooks(self, monkeypatch):
        hook_log = []

        async def fake_fetch(kirak, model_name, params, current_user, conn=None):
            return {"status": "success", "data": [{"id": 1, "title": "T"}]}

        monkeypatch.setattr("kirak.core.operations.graphql._fetch", fake_fetch)

        kirak = _make_mock_kirak()

        async def track(model, hook_type, payload, user):
            hook_log.append(hook_type)
            return payload

        kirak.run_hooks = AsyncMock(side_effect=track)

        qb = GraphQLQueryBuilder(kirak, _ADMIN)
        model_config = _MODELS["posts"]
        await qb._execute_simple_query("posts", model_config, {})

        assert "before_fetch" in hook_log
        assert "after_fetch" in hook_log
        assert hook_log.index("before_fetch") < hook_log.index("after_fetch")

    @pytest.mark.asyncio
    async def test_search_fires_before_and_after_hooks(self, monkeypatch):
        hook_log = []

        async def fake_search(kirak, model_name, params, current_user, conn=None):
            return {"status": "success", "data": [{"id": 1, "title": "T"}]}

        monkeypatch.setattr("kirak.core.operations.graphql._search", fake_search)

        kirak = _make_mock_kirak()

        async def track(model, hook_type, payload, user):
            hook_log.append(hook_type)
            return payload

        kirak.run_hooks = AsyncMock(side_effect=track)

        qb = GraphQLQueryBuilder(kirak, _ADMIN)
        model_config = _MODELS["posts"]
        await qb._execute_simple_query("posts", model_config, {"search": "hello"})

        assert "before_search" in hook_log
        assert "after_search" in hook_log
        assert hook_log.index("before_search") < hook_log.index("after_search")


# ---------------------------------------------------------------------------
# GraphQL-level dispatch hooks (before_graphql / after_graphql)
# ---------------------------------------------------------------------------

class TestGraphQLLevelHooks:
    """before_graphql/after_graphql fire via dispatch() with model_name='graphql'."""

    def _make_module(self, fake_op):
        mod = BaseModule(slug="test-graphql-level")
        mod.operations = {"_graphql": fake_op}
        return mod

    @pytest.mark.asyncio
    async def test_before_and_after_fire_in_order(self):
        hook_log = []

        async def fake_graphql(self_mod, model_name, payload, current_user):
            hook_log.append("operation")
            return {"statusCode": 200, "status": "success", "data": {}}

        mod = self._make_module(fake_graphql)

        async def before_hook(payload):
            hook_log.append("before_graphql")
            return payload

        async def after_hook(payload):
            hook_log.append("after_graphql")
            return payload

        mod.on("graphql").hook("before_graphql")(before_hook)
        mod.on("graphql").hook("after_graphql")(after_hook)

        token = set_user_context({"role": "admin", "id": 1})
        try:
            await mod.dispatch("graphql", "graphql", {"query": "{ posts { id } }"})
        finally:
            reset_user_context(token)

        assert hook_log == ["before_graphql", "operation", "after_graphql"]

    @pytest.mark.asyncio
    async def test_before_graphql_can_modify_payload(self):
        received = {}

        async def fake_graphql(self_mod, model_name, payload, current_user):
            received["payload"] = payload
            return {"statusCode": 200, "status": "success", "data": {}}

        mod = self._make_module(fake_graphql)

        async def inject_var(payload):
            return {**payload, "variables": {"injected": True}}

        mod.on("graphql").hook("before_graphql")(inject_var)

        token = set_user_context({"role": "admin", "id": 1})
        try:
            await mod.dispatch("graphql", "graphql", {"query": "{ posts { id } }"})
        finally:
            reset_user_context(token)

        assert received["payload"]["variables"] == {"injected": True}


# ---------------------------------------------------------------------------
# The DEBUG log names a payload's keys, never its values
# ---------------------------------------------------------------------------

class TestHookLogHasNoValues:
    """A payload may hold an OAuth code, a state cookie or a connect ticket; the redaction filter does not know
    those names, so the hook log never writes values."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_async", [True, False])
    async def test_debug_lines_name_the_keys_only(self, is_async):
        module = _make_module()
        payload = {"code": "oauth-code-value", "state": "signed-state-value", "cookie": "cookie-value"}

        async def async_hook(p):
            return {**p, "ticket": "ticket-value"}

        def sync_hook(p):
            return {**p, "ticket": "ticket-value"}

        module.on("integrations").hook("before_finish_connect")(async_hook if is_async else sync_hook)
        with patch.object(module, "_logger", MagicMock()) as logger:
            await module.run_hooks("integrations", "before_finish_connect", payload, {})
        logged = " ".join(str(call.args[0]) for call in logger.debug.call_args_list)
        assert "code" in logged and "ticket" in logged
        for value in ("oauth-code-value", "signed-state-value", "cookie-value", "ticket-value"):
            assert value not in logged
