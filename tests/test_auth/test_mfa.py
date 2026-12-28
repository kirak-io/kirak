"""MFA with several authenticator apps per user, on a real SQLite database: setup, activation,
sign-in codes used once, backup codes, removal, the limit, and the refusals of an empty secret."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio

import pyotp

from kirak.auth.operations.close_account import _check_mfa
from kirak.auth.operations.disable_mfa import _disable_mfa
from kirak.auth.operations.mfa_methods import _list_mfa_methods, _regenerate_backup_codes, _remove_mfa_method
from kirak.auth.operations.setup_mfa import _setup_mfa
from kirak.auth.operations.verify_mfa import _verify_mfa
from kirak.auth.utils import mfa
from kirak.core.builtin_models import load_builtin_models
from kirak.core.context import as_system
from kirak.core.exceptions import AuthenticationError, KirakException, NotFoundError, ValidationError
from kirak.core.utils.rate_limit import RateLimiter
from tests.db_engines import ENGINES, connect_config, sqlite_engine

MODELS = json.loads((__import__("pathlib").Path(mfa.__file__).parents[1] / "auth_models.json").read_text())
# The real per-user code counter runs on the test database.
MODELS = {**MODELS, "kirak_rate_limits": load_builtin_models([], {})["kirak_rate_limits"]}
CALLER = {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "u@example.com"}


async def _engine(name, tmp_path_factory):
    """SQLite always; MySQL and Postgres too with KIRAK_INTEGRATION=1 (tests/docker-compose.yml)."""
    if name == "sqlite":
        return await sqlite_engine(tmp_path_factory.mktemp("mfa") / "mfa.db", MODELS)
    from kirak.cli.ddl import generate_create_table
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(name, connect_config(name, tmp_path_factory, pool_max=4))
    await db.connect()
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for table, config in MODELS.items():
                await cur.execute(f"DROP TABLE IF EXISTS {table}")
                for statement in generate_create_table(table, config, name).split(";\n"):
                    if statement.strip():
                        await cur.execute(statement)
    return CrudEngine(models=MODELS, db_pool=db, auth=None)


@pytest_asyncio.fixture(params=ENGINES if os.getenv("KIRAK_INTEGRATION") else ("sqlite",))
async def auth(request, tmp_path_factory, monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret-key-must-be-at-least-32-bytes!!")
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    engine = await _engine(request.param, tmp_path_factory)
    engine.manifest = SimpleNamespace(project_name="Test App")
    with as_system():
        await engine.create("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "u@example.com", "role": "user"})
    yield SimpleNamespace(kirak=engine, logger=logging.getLogger("test_mfa"))
    await engine.db.disconnect()


def _secret(result):
    return parse_qs(urlparse(result["data"]["provisioning_uri"]).query)["secret"][0]


def _code(secret, steps_ahead=0):
    """A valid code; steps_ahead=1 is the next 30-second code (accepted as clock drift), so a test can sign
    in again after a code of the current step was used."""
    return pyotp.TOTP(secret).at(int(time.time()) + 30 * steps_ahead)


async def _setup(auth, **params):
    return await _setup_mfa(auth, "auth", {**params, "_kirak_caller": dict(CALLER)})


async def _verify(auth, code, action="activate", **params):
    return await _verify_mfa(auth, "auth", {"code": code, "action": action, **params, "_kirak_caller": dict(CALLER)})


async def _enabled_app(auth, name="Phone"):
    """A confirmed authenticator: returns (setup result, secret)."""
    setup = await _setup(auth, name=name)
    secret = _secret(setup)
    await _verify(auth, _code(secret))
    return setup, secret


async def _lock(auth, wrong=None):
    """MAX_FAILURES wrong codes (by default to check_code): the user is locked after them."""
    wrong = wrong or (lambda: mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000"))
    for _ in range(mfa.MAX_FAILURES):
        with pytest.raises(AuthenticationError) as ei:
            await wrong()
        assert ei.value.code == "INVALID_MFA_CODE"


class TestSetupAndActivate:
    async def test_first_setup_returns_backup_codes_and_does_not_sign_in_yet(self, auth):
        result = await _setup(auth, name="iPhone")
        assert len(result["data"]["backup_codes"]) == 10
        assert "Test%20App:u%40example.com" in result["data"]["provisioning_uri"]
        assert not await mfa.mfa_enabled(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")

    async def test_setup_is_audited(self, auth, audit_events):
        await _setup(auth, name="iPhone")
        assert [(e["event_type"], e["actor_id"]) for e in audit_events] == [("auth.mfa_setup_started", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")]

    async def test_the_first_code_from_the_new_app_activates_it(self, auth):
        setup = await _setup(auth)
        result = await _verify(auth, _code(_secret(setup)), method_id=setup["data"]["method_id"])
        assert result["data"] == {"enabled": True, "method_id": setup["data"]["method_id"]}
        assert await mfa.mfa_enabled(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")

    async def test_a_backup_code_does_not_activate(self, auth):
        setup = await _setup(auth)
        with pytest.raises(AuthenticationError) as ei:
            await _verify(auth, setup["data"]["backup_codes"][0])
        assert ei.value.code == "INVALID_MFA_CODE"

    async def test_nothing_to_activate(self, auth):
        with pytest.raises(NotFoundError):
            await _verify(auth, "123456")

    async def test_without_an_email_the_app_shows_the_app_name_only(self, auth):
        """The label was `user <id>`, the internal id. A signed-in caller carries no phone
        number, so that branch never ran; the app's name alone names the account."""
        result = await _setup_mfa(auth, "auth", {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "phone_number": "+15550001"}})
        uri = result["data"]["provisioning_uri"]
        assert uri.startswith("otpauth://totp/Test%20App:Test%20App?")
        assert "user" not in uri.split("?")[0].lower() and "15550001" not in uri


class TestSeveralAuthenticators:
    async def test_adding_one_when_mfa_is_on_needs_a_code(self, auth):
        # A stolen access token alone cannot add (or, before, reset) an authenticator.
        await _enabled_app(auth)
        with pytest.raises(KirakException) as ei:
            await _setup(auth, name="Laptop")
        assert ei.value.code == "MFA_REQUIRED" and ei.value.status_code == 403
        assert await mfa.mfa_enabled(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")

    async def test_a_second_one_keeps_the_first_and_both_sign_in(self, auth):
        _, first = await _enabled_app(auth)
        second_setup = await _setup(auth, name="Laptop", code=_code(first, 1))
        assert "backup_codes" not in second_setup["data"]
        second = _secret(second_setup)
        await _verify(auth, _code(second))

        names = [m["name"] for m in (await _list_mfa_methods(auth, "auth", {"_kirak_caller": dict(CALLER)}))["data"]["methods"]]
        assert names == ["Phone", "Laptop"]
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(second, 1)) == "totp"

    async def test_a_code_is_accepted_only_once(self, auth):
        _, secret = await _enabled_app(auth)
        code = _code(secret, 1)
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", code) == "totp"
        with pytest.raises(AuthenticationError) as ei:
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", code)
        assert ei.value.code == "INVALID_MFA_CODE"

    async def test_an_older_code_than_the_last_used_is_refused(self, auth):
        _, secret = await _enabled_app(auth)
        await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1))
        with pytest.raises(AuthenticationError):
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, -1))

    async def test_at_most_five(self, auth, monkeypatch):
        _, secret = await _enabled_app(auth)
        for i in range(mfa.MAX_METHODS - 1):
            monkeypatch.setattr(mfa, "check_code", _accept)
            added = await _setup(auth, name=f"app {i}", code="anything")
            await _verify(auth, _code(_secret(added)))
        with pytest.raises(KirakException) as ei:
            await _setup(auth, name="sixth", code="anything")
        assert ei.value.code == "MFA_METHOD_LIMIT" and ei.value.status_code == 409


async def _accept(auth, user_id, code):
    return "totp"


class TestBackupCodes:
    async def test_a_backup_code_signs_in_once(self, auth):
        setup, _ = await _enabled_app(auth)
        backup = setup["data"]["backup_codes"][0]
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", backup) == "backup"
        with pytest.raises(AuthenticationError):
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", backup)
        assert await mfa.backup_codes_remaining(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001") == 9

    async def test_new_backup_codes_replace_the_old(self, auth):
        setup, secret = await _enabled_app(auth)
        result = await _regenerate_backup_codes(auth, "auth", {"code": _code(secret, 1), "_kirak_caller": dict(CALLER)})
        with pytest.raises(AuthenticationError):
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", setup["data"]["backup_codes"][0])
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", result["data"]["backup_codes"][0]) == "backup"


class TestRemoveAndDisable:
    async def test_removing_a_confirmed_one_needs_a_code(self, auth):
        setup, _ = await _enabled_app(auth)
        with pytest.raises(ValidationError):
            await _remove_mfa_method(auth, "auth", {"method_id": setup["data"]["method_id"], "_kirak_caller": dict(CALLER)})

    async def test_removing_the_last_one_turns_mfa_off(self, auth):
        setup, _ = await _enabled_app(auth)
        result = await _remove_mfa_method(auth, "auth", {
            "method_id": setup["data"]["method_id"], "code": setup["data"]["backup_codes"][0],
            "_kirak_caller": dict(CALLER)})
        assert result["data"]["enabled"] is False
        assert await mfa.backup_codes_remaining(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001") == 0

    async def test_another_users_authenticator_is_not_found(self, auth):
        setup, secret = await _enabled_app(auth)
        with pytest.raises(NotFoundError):
            await _remove_mfa_method(auth, "auth", {"method_id": setup["data"]["method_id"], "code": _code(secret, 1),
                                                    "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}})

    async def test_disable_is_audited(self, auth, audit_events):
        _, secret = await _enabled_app(auth)
        await _disable_mfa(auth, "auth", {"code": _code(secret, 1), "_kirak_caller": dict(CALLER)})
        disabled = [e for e in audit_events if e["event_type"] == "auth.mfa_disabled"]
        assert [e["actor_id"] for e in disabled] == ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"]

    async def test_disable_removes_everything(self, auth):
        _, secret = await _enabled_app(auth)
        result = await _disable_mfa(auth, "auth", {"code": _code(secret, 1), "_kirak_caller": dict(CALLER)})
        assert result["data"]["enabled"] is False
        assert not await mfa.mfa_enabled(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")

    async def test_close_account_asks_for_the_code(self, auth):
        _, secret = await _enabled_app(auth)
        with pytest.raises(KirakException) as ei:
            await _check_mfa(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "")
        assert ei.value.code == "MFA_REQUIRED"
        await _check_mfa(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1))


class TestRefusals:
    async def test_five_wrong_codes_lock_mfa(self, auth):
        await _enabled_app(auth)
        for _ in range(mfa.MAX_FAILURES):
            with pytest.raises(AuthenticationError) as ei:
                await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000")
            assert ei.value.code == "INVALID_MFA_CODE"
        with pytest.raises(AuthenticationError) as ei:
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000")
        assert ei.value.code == "MFA_LOCKED"

    async def test_a_locked_user_s_correct_code_is_refused_and_not_used_up(self, auth):
        # The lock is checked before the code, so guessing on after the lock never signs in.
        setup, secret = await _enabled_app(auth)
        await _lock(auth)
        for code in (_code(secret, 1), setup["data"]["backup_codes"][0]):
            with pytest.raises(AuthenticationError) as ei:
                await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", code)
            assert ei.value.code == "MFA_LOCKED"
        assert await mfa.backup_codes_remaining(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001") == 10

    async def test_a_locked_user_cannot_activate_an_authenticator(self, auth):
        setup = await _setup(auth)
        await _lock(auth, lambda: _verify(auth, "000000"))
        with pytest.raises(AuthenticationError) as ei:
            await _verify(auth, _code(_secret(setup)))
        assert ei.value.code == "MFA_LOCKED"
        assert not await mfa.mfa_enabled(auth.kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")

    async def test_a_correct_code_clears_the_count(self, auth):
        _, secret = await _enabled_app(auth)
        for _ in range(mfa.MAX_FAILURES - 1):
            with pytest.raises(AuthenticationError):
                await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000")
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1)) == "totp"
        for _ in range(mfa.MAX_FAILURES):
            with pytest.raises(AuthenticationError) as ei:
                await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000")
            assert ei.value.code == "INVALID_MFA_CODE"

    async def test_concurrent_guesses_are_capped(self, auth):
        # Counted before the check: a burst cannot slip past the lock.
        await _enabled_app(auth)
        results = await asyncio.gather(*(mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000") for _ in range(20)),
                                       return_exceptions=True)
        codes = [r.code for r in results]
        assert codes.count("INVALID_MFA_CODE") <= mfa.MAX_FAILURES
        assert codes.count("INVALID_MFA_CODE") + codes.count("MFA_LOCKED") == 20

    async def test_a_counter_error_refuses_the_code(self, auth, monkeypatch):
        _, secret = await _enabled_app(auth)
        with monkeypatch.context() as patched:
            patched.setattr(RateLimiter, "check", AsyncMock(side_effect=RuntimeError("db down")))
            with pytest.raises(KirakException) as ei:
                await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1))
        assert (ei.value.code, ei.value.status_code) == ("AUTH_UNAVAILABLE", 503)
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1)) == "totp"  # not used up by the refusal

    async def test_redis_counter_locks_and_clears(self, auth, monkeypatch):
        fakeredis = pytest.importorskip("fakeredis")
        client = fakeredis.FakeAsyncRedis(decode_responses=True)
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://fake")
        monkeypatch.setattr("kirak.core.utils.redis_rate_limit.get_redis_client", AsyncMock(return_value=client))
        _, secret = await _enabled_app(auth)
        for _ in range(mfa.MAX_FAILURES - 1):
            with pytest.raises(AuthenticationError):
                await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "000000")
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1)) == "totp"
        await _lock(auth)
        with pytest.raises(AuthenticationError) as ei:
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 2))
        assert ei.value.code == "MFA_LOCKED"
        await client.aclose()

    def test_empty_secret_never_matches(self):
        # A code computed from an empty key must not pass. pyotp 2.10+ refuses an empty key,
        # so the code is computed here (RFC 6238: HMAC-SHA1 of the time step, 6 digits).
        digest = hmac.new(b"", struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        code = f"{(int.from_bytes(digest[offset:offset + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"
        assert mfa.matching_step("", code, 0) is None

    def test_a_non_ascii_code_is_just_wrong(self):
        assert mfa.matching_step(pyotp.random_base32(), "١٢٣٤٥٦", 0) is None

    async def test_a_secret_that_does_not_decrypt_is_an_error(self, auth):
        await _enabled_app(auth)
        with as_system():
            await auth.kirak.update(mfa.METHODS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {"totp_secret": "not-valid"})
        with pytest.raises(KirakException) as ei:
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "123456")
        assert ei.value.code == "ENCRYPTION_KEY_UNKNOWN"

    async def test_a_secret_cleared_by_key_rotation_leaves_backup_codes(self, auth):
        # A key rotation clears a secret that no longer decrypts; the user still signs in with a backup code.
        setup, secret = await _enabled_app(auth)
        with as_system():
            await auth.kirak.update(mfa.METHODS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {"totp_secret": ""})
        with pytest.raises(AuthenticationError):
            await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", _code(secret, 1))
        assert await mfa.check_code(auth, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", setup["data"]["backup_codes"][0]) == "backup"
