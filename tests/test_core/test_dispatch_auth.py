import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from kirak.core.base_module import BaseModule
from kirak.core.exceptions import AuthenticationError


@pytest.mark.asyncio
async def test_dispatch_propagates_auth_exception():
    mod = BaseModule(models={"widgets": {}}, db_pool=None, auth=MagicMock(), slug="kirak")
    mod.operations = {"_fetch": AsyncMock(return_value={"statusCode": 200})}

    async def _raise(*a, **k):
        raise AuthenticationError("bad key", code="INVALID_API_KEY")

    with patch("kirak.auth.operations.get_current_user.get_auth_dependency", return_value=_raise):
        with patch("kirak.core.base_module.get_request_context", return_value=MagicMock()):
            with patch("kirak.core.base_module.get_user_context", return_value=None):
                with pytest.raises(AuthenticationError):
                    await mod.dispatch("widgets", "fetch", {})
    mod.operations["_fetch"].assert_not_called()


async def _dispatch_seen_by_hook(caller):
    """What get_user_context() returns inside a before_ hook of a script-mode call by `caller`."""
    from kirak.core.context import get_user_context, user_context

    mod = BaseModule(models={"widgets": {}}, db_pool=None, auth=MagicMock(), slug="kirak")
    mod.operations = {"_fetch": AsyncMock(return_value={"statusCode": 200})}
    seen = []
    mod.hooks = {"widgets": {"before_fetch": [lambda payload: seen.append(get_user_context())]}}
    with patch("kirak.core.base_module.get_request_context", return_value=None):
        with user_context(caller):
            await mod.dispatch("widgets", "fetch", {})
            assert get_user_context() == caller
    return seen[0]


@pytest.mark.asyncio
async def test_script_mode_hooks_see_the_caller():
    """A hook scoping by caller (the vector tenant hook) works in scripts and agent runs."""
    caller = {"role": "user", "user_id": 42, "token": None}
    assert await _dispatch_seen_by_hook(caller) == caller


@pytest.mark.asyncio
async def test_script_mode_hooks_never_see_system():
    from kirak.core.context import SYSTEM_USER

    assert await _dispatch_seen_by_hook(dict(SYSTEM_USER)) is None
