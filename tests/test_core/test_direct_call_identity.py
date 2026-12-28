"""
Who a direct facade call (kirak.fetch(...), kirak.create(...), ...) runs as.

Documented in docs/guides/crud-operations.md ("Who a direct call runs as"); these
tests pin the behavior the docs describe.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.access import AccessPolicyEngine
from kirak.core.base_module import BaseModule
from kirak.core.context import reset_user_context, set_user_context

GUEST = "guest"
SYSTEM_USER = {"role": "system", "token": None, "user_id": None}
ALICE = {"role": "user", "user_id": 7}


def _module(seen: list) -> BaseModule:
    mod = BaseModule(models={"posts": {}}, db_pool=None, auth=MagicMock(), slug="kirak")

    async def fetch(_self, _model, payload, current_user):
        seen.append(current_user)
        return {"statusCode": 200}

    mod.operations = {"_fetch": fetch}
    return mod


@pytest.mark.asyncio
async def test_no_request_and_no_context_runs_as_guest():
    seen: list = []
    await _module(seen).dispatch("posts", "fetch", {})
    assert seen[0]["role"] == GUEST


@pytest.mark.asyncio
async def test_set_user_context_runs_as_that_user():
    seen: list = []
    token = set_user_context(ALICE)
    try:
        await _module(seen).dispatch("posts", "fetch", {})
    finally:
        reset_user_context(token)
    assert seen[0] == ALICE


@pytest.mark.asyncio
async def test_set_system_context_runs_as_system():
    seen: list = []
    token = set_user_context(SYSTEM_USER)
    try:
        await _module(seen).dispatch("posts", "fetch", {})
    finally:
        reset_user_context(token)
    assert seen[0]["role"] == "system"


@pytest.mark.asyncio
async def test_inside_a_request_runs_as_the_caller():
    seen: list = []
    request = MagicMock()
    request.state.kirak_oauth_tokens = None
    request.headers = {"authorization": "Bearer abc"}
    resolve = AsyncMock(return_value=ALICE)
    with patch("kirak.core.base_module.get_request_context", return_value=request):
        with patch("kirak.auth.operations.get_current_user._authenticate_bearer", resolve):
            await _module(seen).dispatch("posts", "fetch", {})
    assert seen[0] == ALICE


async def _seen_by_call_from_hook(outer):
    seen: list = []
    mod = _module(seen)

    async def run_hooks(model, hook_type, payload, current_user):
        if hook_type == "after_fetch" and len(seen) == 1:
            await mod.dispatch("posts", "fetch", {})
        return payload

    mod.run_hooks = run_hooks
    token = set_user_context(outer)
    try:
        await mod.dispatch("posts", "fetch", {})
    finally:
        reset_user_context(token)
    assert seen[0] == outer
    return seen[1]


@pytest.mark.asyncio
async def test_call_from_a_hook_of_a_user_call_runs_as_that_user():
    """The hooks of a user_context(...) call keep the caller, as over HTTP."""
    assert await _seen_by_call_from_hook(ALICE) == ALICE


@pytest.mark.asyncio
async def test_call_from_a_hook_of_a_system_call_runs_as_guest():
    """dispatch() clears a system context while hooks run, so system never leaks into them."""
    assert (await _seen_by_call_from_hook(SYSTEM_USER))["role"] == GUEST


def test_system_is_subject_to_the_access_block():
    model = {"access": {"fetch": [{"role": "admin"}]}}
    allowed, _, _, _ = AccessPolicyEngine.check_and_get_rls(model, "fetch", SYSTEM_USER)
    assert allowed is False

    model = {"access": {"fetch": [{"role": "system"}]}}
    allowed, _, _, _ = AccessPolicyEngine.check_and_get_rls(model, "fetch", SYSTEM_USER)
    assert allowed is True


def test_system_bypasses_field_level_security():
    model = {
        "schema": {"title": {"type": "string"}, "secret": {"type": "string"}},
        "access": {"fields": {"secret": {"read": ["admin"]}}},
    }
    assert AccessPolicyEngine.get_allowed_read_fields(model, "system") == ["title", "secret"]
    assert "secret" not in AccessPolicyEngine.get_allowed_read_fields(model, "user")


# A condition placeholder that is not a token claim ({tenant_id}) can only come from a
# user context set in code (docs/concepts/access-control.md, "Multi-tenant").
TENANT_MODEL = {"access": {"fetch": [{"role": "user", "condition": "tenant_id = {tenant_id}"}]}}


@pytest.mark.asyncio
async def test_extra_context_keys_reach_the_operation():
    seen: list = []
    token = set_user_context({**ALICE, "tenant_id": 3})
    try:
        await _module(seen).dispatch("posts", "fetch", {})
    finally:
        reset_user_context(token)
    assert seen[0]["tenant_id"] == 3


def test_condition_placeholder_resolves_from_a_context_key():
    allowed, fragment, params, _ = AccessPolicyEngine.check_and_get_rls(
        TENANT_MODEL, "fetch", {**ALICE, "tenant_id": 3}
    )
    assert allowed is True
    assert "tenant_id" in fragment and params == [3]


def test_condition_placeholder_without_the_key_matches_no_rows():
    # A token caller has only user_id / email / role, so {tenant_id} is NULL: no rows.
    allowed, _, params, _ = AccessPolicyEngine.check_and_get_rls(TENANT_MODEL, "fetch", ALICE)
    assert allowed is True
    assert params == [None]
