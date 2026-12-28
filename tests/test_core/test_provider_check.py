# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""ProviderCheckMixin: how check() combines the offline and live checks, handles failures,
and keeps secrets out of its results; and the shared HTTP / AWS result helpers."""
import asyncio

import httpx
import pytest

from kirak.core import provider_check as pc
from kirak.core.provider_check import CheckResult, ProviderCheckMixin


class _Provider(ProviderCheckMixin):
    SECRET_FIELDS = ("api_key", "pin")

    def __init__(self, offline=None, live=None, **config):
        self.config = {"api_key": "sk_live_abcdef123456", **config}
        self.offline = offline
        self.live = live
        self.live_calls = []

    def _check_offline(self):
        return self.offline

    async def _check_live(self, *, write, timeout):
        self.live_calls.append({"write": write, "timeout": timeout})
        if isinstance(self.live, BaseException):
            raise self.live
        if callable(self.live):
            return await self.live()
        return self.live or CheckResult.ok("Authenticated")


class _NoCheck(ProviderCheckMixin):
    config = {}


class TestFlow:
    async def test_a_provider_without_a_check_is_unverified_even_offline(self):
        for live in (True, False):
            result = await _NoCheck().check(live=live)
            assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_NOT_SUPPORTED)

    async def test_live_ok(self):
        provider = _Provider()
        result = await provider.check(write=True, timeout=3)
        assert (result.status, result.layer) == (pc.OK, pc.LIVE)
        assert provider.live_calls == [{"write": True, "timeout": 3}]

    async def test_offline_only_skips_the_network(self):
        provider = _Provider()
        result = await provider.check(live=False)
        assert (result.status, result.layer) == (pc.OK, pc.OFFLINE)
        assert provider.live_calls == []

    async def test_an_offline_failure_stops_the_check(self):
        failure = CheckResult.failed(pc.CREDENTIALS_MALFORMED, "bad", layer=pc.OFFLINE)
        provider = _Provider(offline=failure)
        assert await provider.check() == failure
        assert provider.live_calls == []

    async def test_an_offline_warning_is_kept_when_live_passes(self):
        warning = CheckResult.warning(pc.TEST_MODE_KEY, "Test-mode key", layer=pc.OFFLINE, mode="test")
        result = await _Provider(offline=warning, live=CheckResult.ok("Authenticated", account="a1")).check()
        assert (result.status, result.code, result.layer) == (pc.WARNING, pc.TEST_MODE_KEY, pc.LIVE)
        assert result.message == "Authenticated; Test-mode key"
        assert result.detail == {"account": "a1", "mode": "test"}

    async def test_an_offline_warning_does_not_hide_a_live_failure(self):
        warning = CheckResult.warning(pc.TEST_MODE_KEY, "Test-mode key", layer=pc.OFFLINE)
        live = CheckResult.failed(pc.CREDENTIALS_INVALID, "Rejected")
        assert (await _Provider(offline=warning, live=live).check()).code == pc.CREDENTIALS_INVALID

    async def test_offline_only_returns_the_offline_warning(self):
        warning = CheckResult.warning(pc.TEST_MODE_KEY, "Test-mode key", layer=pc.OFFLINE)
        assert await _Provider(offline=warning).check(live=False) == warning


class TestFailures:
    async def test_timeout(self):
        async def slow():
            await asyncio.sleep(5)
        result = await _Provider(live=slow).check(timeout=0.01)
        assert (result.status, result.code) == (pc.FAILED, pc.PROVIDER_TIMEOUT)

    @pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")])
    async def test_http_timeouts(self, error):
        assert (await _Provider(live=error).check()).code == pc.PROVIDER_TIMEOUT

    @pytest.mark.parametrize("error", [httpx.ConnectError("refused"), ConnectionRefusedError("refused"),
                                       OSError("Name or service not known")])
    async def test_unreachable(self, error):
        result = await _Provider(live=error).check()
        assert (result.status, result.code) == (pc.FAILED, pc.PROVIDER_UNREACHABLE)

    async def test_anything_else_is_inconclusive_not_raised(self):
        result = await _Provider(live=KeyError("indexes")).check()
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)
        assert "KeyError" in result.message


class TestNoSecretLeaves:
    async def test_secret_values_are_masked_in_message_and_detail(self):
        live = CheckResult.failed(pc.CREDENTIALS_INVALID, "Key sk_live_abcdef123456 was rejected",
                                  echoed="sk_live_abcdef123456", nested={"k": ["x sk_live_abcdef123456"]})
        result = await _Provider(live=live).check()
        assert "sk_live_abcdef123456" not in repr(result)
        assert result.message == "Key *** was rejected"
        assert result.detail == {"echoed": "***", "nested": {"k": ["x ***"]}}

    async def test_url_passwords_are_masked(self):
        live = CheckResult.failed(pc.PROVIDER_UNREACHABLE, "Could not connect to redis://user:hunter2@cache:6379/0")
        assert (await _Provider(live=live).check()).message == "Could not connect to redis://***@cache:6379/0"

    async def test_masks_exception_text(self):
        result = await _Provider(live=OSError("refused for sk_live_abcdef123456")).check()
        assert "sk_live_abcdef123456" not in result.message

    async def test_short_secrets_are_not_searched_for(self):
        # A 3-character value would mask ordinary words.
        result = await _Provider(live=CheckResult.ok("Authenticated"), pin="the").check()
        assert result.message == "Authenticated"


def _response(status, body=None):
    return httpx.Response(status, json=body, request=httpx.Request("GET", "https://api.example.com/x"))


class TestHttpHelpers:
    @pytest.mark.parametrize("status,outcome,code", [
        (401, pc.FAILED, pc.CREDENTIALS_INVALID),
        (403, pc.FAILED, pc.PERMISSION_DENIED),
        (404, pc.FAILED, pc.RESOURCE_NOT_FOUND),
        (429, pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
        (500, pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
    ])
    def test_http_failure(self, status, outcome, code):
        result = pc.http_failure(_response(status), "Acme")
        assert (result.status, result.code, result.detail["provider_status"]) == (outcome, code, status)

    @pytest.mark.parametrize("body,expected", [
        ({"error": {"code": "invalid_api_key", "message": "Incorrect API key provided: sk-ab***yz"}}, "invalid_api_key"),
        ({"error": {"status": "PERMISSION_DENIED", "code": 403}}, "PERMISSION_DENIED"),
        ({"error": "unauthorized"}, "unauthorized"),
        ({"code": "not_found"}, "not_found"),
        ({"error": "Invalid key: sk_live_abc"}, None),   # free text is never returned
        (["not", "a", "dict"], None),
    ])
    def test_provider_error_code(self, body, expected):
        assert pc.provider_error_code(_response(400, body)) == expected

    def test_provider_error_code_without_json(self):
        response = httpx.Response(502, text="<html>Bad gateway</html>", request=httpx.Request("GET", "https://x"))
        assert pc.provider_error_code(response) is None

    def test_http_failure_carries_the_provider_code_not_the_message(self):
        body = {"error": {"code": "invalid_api_key", "message": "Incorrect API key provided: sk-ab***yz"}}
        result = pc.http_failure(_response(401, body), "OpenAI")
        assert result.detail["provider_code"] == "invalid_api_key"
        assert "Incorrect" not in result.message


class TestAwsHelper:
    @pytest.mark.parametrize("code,expected", [
        ("InvalidAccessKeyId", pc.CREDENTIALS_INVALID),
        ("SignatureDoesNotMatch", pc.CREDENTIALS_INVALID),
        ("UnrecognizedClientException", pc.CREDENTIALS_INVALID),
        ("AccessDenied", pc.PERMISSION_DENIED),
        ("AccessDeniedException", pc.PERMISSION_DENIED),
        ("NoSuchBucket", pc.RESOURCE_NOT_FOUND),
        ("NotFoundException", pc.RESOURCE_NOT_FOUND),
        ("SlowDown", pc.CHECK_INCONCLUSIVE),
    ])
    def test_codes(self, code, expected):
        result = pc.aws_error_result(code, "S3", "bucket 'b'")
        assert result.code == expected
        assert result.detail == {"provider_code": code}


class TestBaseClasses:
    def test_every_provider_base_class_offers_check(self):
        from kirak.notifications.providers.base import _NotificationProvider
        from kirak.payments.providers.base import PaymentProvider
        from kirak.scheduler.backends.base import QueueBackend
        from kirak.storage.providers.base import StorageProvider
        from kirak.vector.providers.base import _VectorProvider
        for base in (PaymentProvider, _NotificationProvider, StorageProvider, _VectorProvider, QueueBackend):
            assert issubclass(base, ProviderCheckMixin), base.__name__

    def test_check_is_not_timed_as_a_provider_call(self):
        """TimedProviderMixin wraps public async methods a provider class defines; check() is
        inherited from the mixin and never counts toward a request's provider time."""
        from kirak.storage.services.local import LocalProvider
        assert LocalProvider.check is ProviderCheckMixin.check


@pytest.mark.parametrize("code, status, kind", [
    ("InternalServerException", 500, "unavailable"),  # S3 Vectors' 5xx code, in no list
    ("SomethingNew", 503, "unavailable"),
    ("ValidationException", 400, "rejected"),
    ("ValidationException", None, "rejected"),
    ("Throttling", 400, "unavailable"),
])
def test_aws_error_kind_counts_any_5xx_as_unavailable(code, status, kind):
    from kirak.core.provider_check import aws_error_kind
    assert aws_error_kind(code, status) == kind
