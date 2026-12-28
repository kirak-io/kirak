# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Social sign-in in two parts: social-core's provider part ends in a SocialIdentity and
never touches accounts; the account part (kirak/auth/social/accounts.py) is plain async code.
"""
import asyncio
import logging
import threading
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from social_core.backends.github import GithubOAuth2

from kirak.auth.social import accounts
from kirak.core.crypto import decrypt, encrypt
from kirak.auth.social.pipeline import SocialIdentity, identity_from, social_identity
from kirak.auth.social.storage import KirakSocialUser, KirakStorage
from kirak.auth.social.strategy import _DEFAULT_PIPELINE, FastAPIStrategy
from kirak.core.exceptions import AuthenticationError, DatabaseError, KirakException
from kirak.core.manifest import KirakManifest
from tests.test_validation.test_validate import _codes, _project, _validate

ADMIN = {"id": 1, "email": "x@example.com", "role": "admin", "is_verified": True}
UNVERIFIED = {"id": 2, "email": "x@example.com", "role": "user", "is_verified": False}


class _FakeKirak:
    """users and auth_social in memory, behind the facade calls accounts.py makes."""

    def __init__(self, users=(), links=()):
        self.tables: Dict[str, List[Dict[str, Any]]] = {
            "users": [dict(u) for u in users], "auth_social": [dict(link) for link in links]}
        self.fail_next_create: Dict[str, Any] = {}
        self.threads = set()

    def _match(self, row, filters):
        return all(row.get(k) == v for k, v in filters.items() if k != "limit")

    async def fetch(self, model, where=None, **options):
        filters = {**(where or {}), **options}
        self.threads.add(threading.get_ident())
        rows = [dict(r) for r in self.tables[model] if self._match(r, filters)]
        return {"statusCode": 200, "data": rows[: filters.get("limit", 100)]}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        self.threads.add(threading.get_ident())
        racer = self.fail_next_create.pop(model, None)
        if racer is not None:
            # Another sign-in wrote this row first; the insert then fails on the unique key.
            self.tables[model].append(dict(racer))
            raise DatabaseError("create", model)
        row = {"id": len(self.tables[model]) + 100, **payload["data"]}
        self.tables[model].append(row)
        return {"statusCode": 200, "data": {"id": row["id"]}}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        for row in self.tables[model]:
            if self._match(row, payload["where"]):
                row.update(payload["data"])
        return {"statusCode": 200}

    async def destroy(self, model, where, **options):
        filters = dict(where)
        self.tables[model] = [r for r in self.tables[model] if not self._match(r, filters)]
        return {"statusCode": 200}


def _auth(kirak, logger=None, registration="open"):
    """What accounts.sign_in needs of Auth: the engine, a logger, the policy, and the hooks it runs."""
    calls = []

    async def run_hooks(model_name, hook_type, payload, current_user):
        calls.append((hook_type, payload))
        return payload

    if not hasattr(kirak, "manifest"):
        kirak.manifest = SimpleNamespace(auth=SimpleNamespace(registration=registration))
    return SimpleNamespace(kirak=kirak, logger=logger or logging.getLogger("test.social"), model_name="auth",
                           run_hooks=run_hooks, hook_calls=calls)


def _identity(email="x@example.com", verified=True, uid="g-1", extra=None, **details):
    return SocialIdentity(provider="github", uid=uid, details={"email": email, **details},
                          extra_data=extra if extra is not None else {"access_token": "tok"},
                          email_verified=verified)


# ---------------------------------------------------------------------------
# Provider part: social-core returns the identity and never reaches accounts
# ---------------------------------------------------------------------------

class TestProviderPart:
    def test_the_pipeline_has_no_account_steps(self):
        assert _DEFAULT_PIPELINE[-1] == "kirak.auth.social.pipeline.social_identity"
        for step in ("social_user", "associate_user", "load_extra_data", "create_or_link_user", "set_role"):
            assert not any(s.endswith(step) for s in _DEFAULT_PIPELINE)

    def test_social_core_returns_the_identity_as_is(self, monkeypatch):
        """The real social-core pipeline: a non-dict step result ends it and comes back unchanged."""
        monkeypatch.setenv("SOCIAL_AUTH_GITHUB_SECRET", "s")
        backend = GithubOAuth2(FastAPIStrategy(KirakStorage), redirect_uri="https://api.example.com/cb")
        response = {"id": 42, "login": "ada", "email": "Ada@Example.com", "name": "Ada L",
                    "access_token": "tok", "token_type": "bearer"}
        result = backend.strategy.authenticate(backend=backend, response=response)
        identity = identity_from(result)
        assert (identity.provider, identity.uid) == ("github", "42")
        assert identity.details["email"] == "Ada@Example.com"
        assert identity.extra_data["access_token"] == "tok"
        assert identity.email_verified is False  # GitHub sends no verified flag

    def test_the_verified_flag_is_read_from_the_response(self):
        backend = GithubOAuth2(FastAPIStrategy(KirakStorage))
        identity = social_identity(backend, {"email": "a@b.c"}, uid="1", response={"email_verified": True})
        assert identity.email_verified is True

    @pytest.mark.parametrize("block, expected", [({}, False), ({"allow_no_email": False}, False),
                                                 ({"allow_no_email": True}, True)])
    def test_allow_no_email_is_read_from_the_provider_block(self, block, expected):
        manifest = KirakManifest()
        manifest.auth.social = {"github": block}
        strategy = FastAPIStrategy(KirakStorage, kirak=SimpleNamespace(manifest=manifest))
        identity = social_identity(GithubOAuth2(strategy), {}, uid="1", response={})
        assert identity.allow_no_email is expected

    def test_validate_accepts_allow_no_email(self, tmp_path):
        manifest = {"auth": {"social_providers": ["reddit"], "social": {"reddit": {"allow_no_email": True}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert "social_setting_not_allowed" not in _codes(problems), problems

    @pytest.mark.parametrize("result", [None, {"user": "x"}, {"redirect_url": "https://x"}])
    def test_anything_but_an_identity_is_a_failed_sign_in(self, result):
        with pytest.raises(AuthenticationError) as exc_info:
            identity_from(result)
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"

    def test_social_core_cannot_write_accounts(self):
        with pytest.raises(NotImplementedError):
            KirakSocialUser.create_user(email="a@b.c")
        with pytest.raises(NotImplementedError):
            KirakSocialUser.create_social_auth({"id": 1}, "uid", "github")
        assert KirakSocialUser.get_social_auth("github", "uid") is None


# ---------------------------------------------------------------------------
# Account part
# ---------------------------------------------------------------------------

class TestSignIn:
    async def test_runs_on_the_event_loop_thread(self):
        kirak = _FakeKirak()
        await accounts.sign_in(_auth(kirak), _identity())
        assert kirak.threads == {threading.get_ident()}

    async def test_a_linked_account_signs_in(self):
        kirak = _FakeKirak(users=[ADMIN], links=[{"id": 5, "provider": "github", "uid": "g-1", "user_id": 1,
                                                  "extra_data": ""}])
        user = await accounts.sign_in(_auth(kirak), _identity(email="other@example.com", verified=False))
        assert user["id"] == 1 and user["role"] == "admin"
        assert len(kirak.tables["auth_social"]) == 1

    async def test_a_linked_account_needs_no_email(self):
        kirak = _FakeKirak(users=[ADMIN], links=[{"id": 5, "provider": "github", "uid": "g-1", "user_id": 1}])
        user = await accounts.sign_in(_auth(kirak), SocialIdentity(provider="github", uid="g-1"))
        assert user["id"] == 1

    async def test_a_new_account_is_created_and_linked(self):
        kirak = _FakeKirak()
        user = await accounts.sign_in(_auth(kirak), _identity(email="New@Example.com", first_name="Ada", verified=True))
        assert (user["email"], user["role"], user["is_verified"], user["first_name"]) == \
            ("new@example.com", "user", True, "Ada")
        [link] = kirak.tables["auth_social"]
        assert (link["provider"], link["uid"], link["user_id"]) == ("github", "g-1", user["id"])
        assert decrypt(link["extra_data"], aad=str(user["id"])) == {"access_token": "tok"}

    @pytest.mark.parametrize("verified", [True, False])
    async def test_a_new_account_is_verified_only_when_the_provider_says_so(self, verified):
        user = await accounts.sign_in(_auth(_FakeKirak()), _identity(verified=verified))
        assert user["is_verified"] is verified

    async def test_a_verified_email_links_and_keeps_the_role(self):
        kirak = _FakeKirak(users=[ADMIN])
        user = await accounts.sign_in(_auth(kirak), _identity(verified=True))
        assert (user["id"], user["role"]) == (1, "admin")
        assert kirak.tables["auth_social"][0]["user_id"] == 1

    async def test_an_unverified_email_does_not_link_an_existing_account(self):
        kirak = _FakeKirak(users=[UNVERIFIED])
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(kirak), _identity(verified=False))
        assert (exc_info.value.code, exc_info.value.status_code) == ("SOCIAL_EMAIL_NOT_VERIFIED", 409)
        assert kirak.tables["auth_social"] == []

    async def test_a_verified_email_does_not_link_an_unverified_account(self):
        kirak = _FakeKirak(users=[UNVERIFIED])
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(kirak), _identity(verified=True))
        assert (exc_info.value.code, exc_info.value.status_code) == ("SOCIAL_EMAIL_NOT_VERIFIED", 409)
        assert kirak.tables["auth_social"] == []

    async def test_an_unverified_email_links_a_verified_account(self):
        kirak = _FakeKirak(users=[ADMIN])
        user = await accounts.sign_in(_auth(kirak), _identity(verified=False))
        assert (user["id"], user["role"]) == (1, "admin")
        assert kirak.tables["auth_social"][0]["user_id"] == 1

    async def test_a_returning_sign_in_merges_the_new_tokens(self):
        stored = encrypt({"access_token": "old", "scope": "email"}, aad="1")
        kirak = _FakeKirak(users=[ADMIN], links=[{"id": 5, "provider": "github", "uid": "g-1", "user_id": 1,
                                                  "extra_data": stored}])
        await accounts.sign_in(_auth(kirak), _identity(extra={"access_token": "new"}))
        saved = decrypt(kirak.tables["auth_social"][0]["extra_data"], aad="1")
        assert saved == {"access_token": "new", "scope": "email"}

    async def test_no_extra_data_writes_nothing_more(self):
        kirak = _FakeKirak(users=[ADMIN], links=[{"id": 5, "provider": "github", "uid": "g-1", "user_id": 1,
                                                  "extra_data": "keep"}])
        await accounts.sign_in(_auth(kirak), _identity(extra={}))
        assert kirak.tables["auth_social"][0]["extra_data"] == "keep"

    async def test_a_link_to_a_deleted_account_is_replaced(self):
        kirak = _FakeKirak(links=[{"id": 5, "provider": "github", "uid": "g-1", "user_id": 99}])
        user = await accounts.sign_in(_auth(kirak), _identity())
        [link] = kirak.tables["auth_social"]
        assert link["user_id"] == user["id"] != 99


class TestConcurrentFirstSignIn:
    async def test_the_account_created_by_the_other_sign_in_is_used(self):
        kirak = _FakeKirak()
        kirak.fail_next_create["users"] = {"id": 50, "email": "x@example.com", "role": "user", "is_verified": True}
        user = await accounts.sign_in(_auth(kirak), _identity(verified=True))
        assert user["id"] == 50
        assert [link["user_id"] for link in kirak.tables["auth_social"]] == [50]

    async def test_an_unverified_email_still_does_not_link_it(self):
        kirak = _FakeKirak()
        kirak.fail_next_create["users"] = {"id": 50, "email": "x@example.com", "role": "user"}
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(kirak), _identity(verified=False))
        assert exc_info.value.code == "SOCIAL_EMAIL_NOT_VERIFIED"

    async def test_the_link_created_by_the_other_sign_in_is_kept(self):
        kirak = _FakeKirak(users=[ADMIN])
        kirak.fail_next_create["auth_social"] = {"id": 8, "provider": "github", "uid": "g-1", "user_id": 1}
        user = await accounts.sign_in(_auth(kirak), _identity())
        assert user["id"] == 1
        assert len(kirak.tables["auth_social"]) == 1

    async def test_a_failure_that_is_not_a_duplicate_is_raised(self):
        kirak = _FakeKirak()

        async def broken(model, payload):
            raise DatabaseError("create", model)

        kirak.create = broken
        with pytest.raises(DatabaseError):
            await accounts.sign_in(_auth(kirak), _identity())

    async def test_two_first_sign_ins_at_once_end_with_one_account(self):
        kirak = _FakeKirak()
        real_create = kirak.create

        async def unique_create(model, data, **options):
            payload = {"data": data, **options}
            # The unique keys: users.email, auth_social (provider, uid)
            await asyncio.sleep(0)
            data = payload["data"]
            keys = {"users": ("email",), "auth_social": ("provider", "uid")}[model]
            if any(all(r.get(k) == data[k] for k in keys) for r in kirak.tables[model]):
                raise DatabaseError("create", model)
            return await real_create(model, data, **options)

        kirak.create = unique_create
        first, second = await asyncio.gather(accounts.sign_in(_auth(kirak), _identity()),
                                             accounts.sign_in(_auth(kirak), _identity()))
        assert first["id"] == second["id"]
        assert len(kirak.tables["users"]) == 1
        assert len(kirak.tables["auth_social"]) == 1


class TestNoEmail:
    """No email from the provider is a clear 401, and the log says what was missing."""

    @pytest.mark.parametrize("details", [{}, {"first_name": "A"}, {"email": ""}, {"email": None}])
    async def test_the_sign_in_is_refused_with_a_clear_error(self, details):
        identity = SocialIdentity(provider="github", uid="g-1", details=details)
        with pytest.raises(KirakException) as exc_info:
            await accounts.sign_in(_auth(_FakeKirak()), identity)
        assert (exc_info.value.code, exc_info.value.status_code) == ("SOCIAL_EMAIL_MISSING", 401)
        assert "email address" in exc_info.value.message

    async def test_the_log_says_when_the_key_is_missing(self, caplog):
        log = logging.getLogger("test.social")
        with caplog.at_level(logging.ERROR, logger="test.social"), pytest.raises(KirakException):
            await accounts.sign_in(_auth(_FakeKirak(), log),
                                   SocialIdentity(provider="github", uid="1", details={"first_name": "A"}))
        assert "sent no email" in caplog.text

    async def test_the_log_says_when_the_value_is_empty(self, caplog):
        log = logging.getLogger("test.social")
        with caplog.at_level(logging.ERROR, logger="test.social"), pytest.raises(KirakException):
            await accounts.sign_in(_auth(_FakeKirak(), log),
                                   SocialIdentity(provider="github", uid="1", details={"email": ""}))
        assert "sent an empty email" in caplog.text
        assert "sent no email" not in caplog.text

    async def test_the_log_names_the_setting_that_allows_it(self, caplog):
        log = logging.getLogger("test.social")
        with caplog.at_level(logging.ERROR, logger="test.social"), pytest.raises(KirakException):
            await accounts.sign_in(_auth(_FakeKirak(), log), SocialIdentity(provider="reddit", uid="1"))
        assert "auth.social.reddit.allow_no_email" in caplog.text


def _no_email(uid="r-1", **details):
    return SocialIdentity(provider="reddit", uid=uid, details={"email": "", **details},
                          extra_data={"access_token": "tok"}, allow_no_email=True)


class TestAllowNoEmail:
    """A provider block with allow_no_email creates an account with no email, found again by its link."""

    async def test_a_new_account_without_an_email_is_created_and_linked(self):
        kirak = _FakeKirak()
        user = await accounts.sign_in(_auth(kirak), _no_email(first_name="asha_cooks"))
        assert "email" not in user  # stored as NULL, never as "": the unique email takes many NULLs
        assert (user["first_name"], user["role"], user["is_verified"]) == ("asha_cooks", "user", False)
        [link] = kirak.tables["auth_social"]
        assert (link["provider"], link["uid"], link["user_id"]) == ("reddit", "r-1", user["id"])

    async def test_it_is_never_verified(self):
        identity = SocialIdentity(provider="reddit", uid="r-1", allow_no_email=True, email_verified=True)
        user = await accounts.sign_in(_auth(_FakeKirak()), identity)
        assert user["is_verified"] is False

    async def test_the_next_sign_in_finds_it_through_the_link(self):
        kirak = _FakeKirak()
        first = await accounts.sign_in(_auth(kirak), _no_email())
        again = await accounts.sign_in(_auth(kirak), _no_email())
        assert again["id"] == first["id"]
        assert len(kirak.tables["users"]) == 1

    async def test_two_people_get_two_accounts(self):
        kirak = _FakeKirak()
        one = await accounts.sign_in(_auth(kirak), _no_email(uid="r-1"))
        two = await accounts.sign_in(_auth(kirak), _no_email(uid="r-2"))
        assert one["id"] != two["id"]

    async def test_an_email_when_sent_is_still_used(self):
        kirak = _FakeKirak(users=[ADMIN])
        identity = SocialIdentity(provider="reddit", uid="r-1", details={"email": "x@example.com"},
                                  email_verified=True, allow_no_email=True)
        user = await accounts.sign_in(_auth(kirak), identity)
        assert user["id"] == 1

    async def test_two_first_sign_ins_at_once_end_with_one_account(self):
        kirak = _FakeKirak()
        real_create = kirak.create

        async def unique_create(model, data, **options):
            payload = {"data": data, **options}
            await asyncio.sleep(0)
            data = payload["data"]
            if model == "auth_social" and any(
                    (r["provider"], r["uid"]) == (data["provider"], data["uid"]) for r in kirak.tables[model]):
                raise DatabaseError("create", model)
            return await real_create(model, data, **options)

        kirak.create = unique_create
        first, second = await asyncio.gather(accounts.sign_in(_auth(kirak), _no_email()),
                                             accounts.sign_in(_auth(kirak), _no_email()))
        assert first["id"] == second["id"]
        assert [u["id"] for u in kirak.tables["users"]] == [first["id"]]
        assert len(kirak.tables["auth_social"]) == 1

