# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/core/http.py: the host allow-list, retries, error kinds and redaction. No network:
every request goes through httpx.MockTransport."""
import httpx
import pytest

from kirak.core import http as outbound
from kirak.core.exceptions import KirakException

BASE = "https://api.example.com"


class _Script:
    """Answers a list of responses or exceptions in order and records each request."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def sleeps(monkeypatch):
    waited = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(outbound, "_sleep", fake_sleep)
    return waited


def _client(script, hosts=("api.example.com",), **kw):
    return outbound.client(allowed_hosts=hosts, transport=httpx.MockTransport(script.handler), **kw)


class TestHostAllowList:
    async def test_allowed_host_is_sent(self):
        script = _Script(httpx.Response(200, json={"ok": True}))
        async with _client(script) as c:
            response = await c.get(f"{BASE}/user")
        assert response.status_code == 200 and len(script.requests) == 1

    async def test_other_host_is_refused_before_sending(self):
        script = _Script(httpx.Response(200))
        async with _client(script, hosts=("api.example.com",)) as c:
            with pytest.raises(outbound.HostNotAllowed) as ei:
                await c.get("https://evil.example.net/steal")
        assert ei.value.code == outbound.HOST_NOT_ALLOWED
        assert script.requests == []

    async def test_host_error_code_is_the_callers(self):
        script = _Script(httpx.Response(200))
        async with _client(script, host_error_code="INTEGRATION_HOST_NOT_ALLOWED") as c:
            with pytest.raises(outbound.HostNotAllowed) as ei:
                await c.get("https://other.example.net/")
        assert ei.value.code == "INTEGRATION_HOST_NOT_ALLOWED"

    async def test_redirect_to_another_host_is_refused(self):
        script = _Script(httpx.Response(302, headers={"location": "https://evil.example.net/"}),
                         httpx.Response(200))
        async with _client(script) as c:
            with pytest.raises(outbound.HostNotAllowed):
                await c.get(f"{BASE}/start", follow_redirects=True)
        assert len(script.requests) == 1

    async def test_host_match_is_case_insensitive(self):
        script = _Script(httpx.Response(200))
        async with _client(script, hosts=("API.Example.com",)) as c:
            assert (await c.get("https://api.EXAMPLE.com/x")).status_code == 200


class TestRetries:
    async def test_get_is_retried_on_503_then_succeeds(self, sleeps):
        script = _Script(httpx.Response(503), httpx.Response(200, json={"ok": 1}))
        async with _client(script) as c:
            response = await outbound.send(c, "GET", f"{BASE}/x", error_code="X")
        assert response.status_code == 200
        assert len(script.requests) == 2 and sleeps == [1.0]

    async def test_retry_after_seconds_is_honoured(self, sleeps):
        script = _Script(httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200))
        async with _client(script) as c:
            await outbound.send(c, "GET", f"{BASE}/x", error_code="X")
        assert sleeps == [7.0]

    async def test_retry_after_is_capped_at_sixty_seconds(self, sleeps):
        script = _Script(httpx.Response(429, headers={"retry-after": "3600"}), httpx.Response(200))
        async with _client(script) as c:
            await outbound.send(c, "GET", f"{BASE}/x", error_code="X")
        assert sleeps == [outbound.MAX_RETRY_WAIT_SECONDS]

    async def test_retry_after_http_date_is_parsed(self, sleeps):
        when = "Mon, 19 Oct 2026 12:00:30 GMT"
        script = _Script(httpx.Response(503, headers={"retry-after": when}), httpx.Response(200))
        async with _client(script) as c:
            await outbound.send(c, "GET", f"{BASE}/x", error_code="X")
        assert 0 <= sleeps[0] <= outbound.MAX_RETRY_WAIT_SECONDS

    async def test_post_is_not_retried_by_default(self, sleeps):
        script = _Script(httpx.Response(503), httpx.Response(200))
        async with _client(script) as c:
            response = await outbound.send(c, "POST", f"{BASE}/charge", error_code="X")
        assert response.status_code == 503
        assert len(script.requests) == 1 and sleeps == []

    async def test_post_is_retried_when_the_caller_says_so(self, sleeps):
        script = _Script(httpx.Response(503), httpx.Response(200))
        async with _client(script) as c:
            response = await outbound.send(c, "POST", f"{BASE}/charge", error_code="X", retry=True)
        assert response.status_code == 200 and len(script.requests) == 2

    async def test_retries_stop_after_the_limit(self, sleeps):
        script = _Script(httpx.Response(500))
        async with _client(script) as c:
            response = await outbound.send(c, "GET", f"{BASE}/x", error_code="X")
        assert response.status_code == 500
        assert len(script.requests) == outbound.MAX_RETRIES + 1
        assert sleeps == [1.0, 2.0, 4.0]

    async def test_transport_error_is_retried_then_unavailable(self, sleeps):
        script = _Script(httpx.ConnectError("boom"))
        async with _client(script) as c:
            with pytest.raises(outbound.GatewayUnavailable) as ei:
                await outbound.send(c, "GET", f"{BASE}/x", error_code="X")
        assert ei.value.code == "X_UNAVAILABLE"
        assert len(script.requests) == outbound.MAX_RETRIES + 1

    async def test_retry_after_beyond_max_wait_is_not_waited_for(self, sleeps):
        script = _Script(httpx.Response(429, headers={"retry-after": "30"}), httpx.Response(200))
        async with _client(script) as c:
            response = await outbound.send(c, "GET", f"{BASE}/x", error_code="X", max_wait=2.0)
        assert response.status_code == 429
        assert len(script.requests) == 1 and sleeps == []

    async def test_retry_after_within_max_wait_is_honoured(self, sleeps):
        script = _Script(httpx.Response(503, headers={"retry-after": "1"}), httpx.Response(200))
        async with _client(script) as c:
            response = await outbound.send(c, "GET", f"{BASE}/x", error_code="X", max_wait=2.0)
        assert response.status_code == 200 and sleeps == [1.0]

    async def test_max_wait_caps_the_backoff(self, sleeps):
        script = _Script(httpx.Response(500))
        async with _client(script) as c:
            await outbound.send(c, "GET", f"{BASE}/x", error_code="X", max_wait=1.5)
        assert sleeps == [1.0, 1.5, 1.5]

    async def test_retry_delay_can_refuse_a_retry(self, sleeps):
        script = _Script(httpx.Response(429, json={"error": "no credit"}), httpx.Response(200))
        async with _client(script) as c:
            response = await outbound.send(c, "GET", f"{BASE}/x", error_code="X",
                                           retry_delay=lambda response, wait: None)
        assert response.status_code == 429
        assert len(script.requests) == 1 and sleeps == []

    async def test_retry_delay_sets_the_wait_within_the_cap(self, sleeps):
        script = _Script(httpx.Response(429), httpx.Response(429), httpx.Response(200))
        async with _client(script) as c:
            await outbound.send(c, "GET", f"{BASE}/x", error_code="X", max_wait=10.0,
                                retry_delay=lambda response, wait: 5.5 if wait == 1.0 else 99.0)
        assert sleeps == [5.5, 10.0]

    async def test_timeout_on_post_is_unavailable_and_not_repeated(self, sleeps):
        script = _Script(httpx.ReadTimeout("slow"))
        async with _client(script) as c:
            with pytest.raises(outbound.GatewayUnavailable) as ei:
                await outbound.send(c, "POST", f"{BASE}/charge", error_code="X")
        assert "timed out" in ei.value.message
        assert len(script.requests) == 1


class TestClassify:
    def test_success_passes_through(self):
        response = httpx.Response(200, json={})
        assert outbound.classify(response, "X") is response

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_rate_limit_and_server_errors_are_unavailable(self, status):
        with pytest.raises(outbound.GatewayUnavailable) as ei:
            outbound.classify(httpx.Response(status, json={}), "X")
        assert ei.value.kind == outbound.KIND_UNAVAILABLE
        assert ei.value.status_code == 502

    @pytest.mark.parametrize("status", [401, 403])
    def test_refused_credentials_are_unavailable_not_the_callers_fault(self, status):
        with pytest.raises(outbound.GatewayError) as ei:
            outbound.classify(httpx.Response(status, json={}), "X")
        assert ei.value.kind == outbound.KIND_UNAVAILABLE
        assert ei.value.status_code == 502

    def test_other_client_errors_are_rejected(self):
        with pytest.raises(outbound.GatewayError) as ei:
            outbound.classify(httpx.Response(400, json={"error": {"message": "bad amount"}}), "X")
        assert ei.value.kind == outbound.KIND_REJECTED
        assert ei.value.status_code == 400
        assert ei.value.reason == "bad amount"

    def test_public_error_drops_the_raw_body(self):
        with pytest.raises(outbound.GatewayError) as ei:
            outbound.classify(httpx.Response(400, json={"error": {"message": "nope",
                                                                  "internal": "SECRET-ROW-DATA"}}), "X")
        public = ei.value.public()
        assert isinstance(public, KirakException)
        assert public.message == "The provider rejected the request"
        assert "SECRET-ROW-DATA" not in str(public.details)
        assert public.details == {"kind": "rejected", "reason": "nope"}

    def test_reason_and_body_are_scrubbed(self):
        with pytest.raises(outbound.GatewayError) as ei:
            outbound.classify(httpx.Response(400, json={"error": {"message": "ops@acme-corp.example failed"}}),
                              "X")
        assert "ops@acme-corp.example" not in (ei.value.reason or "")
        assert "ops@acme-corp.example" not in str(ei.value.details)

    def test_json_error_body_stays_parsed(self):
        """Callers read fields of the body (PayPal's issue, Paddle's error code) to decide what to do."""
        body = {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "PAYER_ACTION_REQUIRED"}]}
        with pytest.raises(outbound.GatewayError) as ei:
            outbound.classify(httpx.Response(422, json=body), "X")
        assert ei.value.details == {"status": 422, "body": body}

    def test_text_error_body_is_kept_as_text(self):
        with pytest.raises(outbound.GatewayError) as ei:
            outbound.classify(httpx.Response(422, text="not json"), "X")
        assert ei.value.details["body"] == "not json"


class TestProviderError:
    @pytest.mark.parametrize("status, kind", [(400, "rejected"), (404, "rejected"), (422, "rejected"),
                                              (200, "rejected"), (401, "unavailable"), (403, "unavailable"),
                                              (429, "unavailable"), (500, "unavailable"), (503, "unavailable")])
    def test_kind_for_status(self, status, kind):
        assert outbound.kind_for_status(status) == kind

    def test_public_shape_keeps_the_module_code_and_provider_fields(self):
        error = outbound.provider_error("IM_ERROR", outbound.KIND_REJECTED, reason="channel_not_found",
                                        provider_status=200, provider_code="channel_not_found", failure_count=None)
        assert (error.code, error.status_code, error.message) == ("IM_ERROR", 400, "The provider rejected the request")
        assert error.details == {"kind": "rejected", "reason": "channel_not_found", "provider_status": 200,
                                 "provider_code": "channel_not_found"}

    def test_reason_is_scrubbed_and_capped(self):
        error = outbound.provider_error("EMAIL_ERROR", outbound.KIND_REJECTED,
                                        reason="ops@acme-corp.example " + "x" * 500)
        assert "ops@acme-corp.example" not in error.details["reason"]
        assert len(error.details["reason"]) == outbound.MAX_REASON_CHARS

    @pytest.mark.parametrize("code, kind", [("InvalidClientTokenId", "unavailable"), ("AccessDenied", "unavailable"),
                                            ("Throttling", "unavailable"), ("NoSuchBucket", "unavailable"),
                                            ("MessageRejected", "rejected"), ("NoSuchKey", "rejected"),
                                            ("InvalidParameterValue", "rejected")])
    def test_aws_error_kind(self, code, kind):
        from kirak.core.provider_check import aws_error_kind

        assert aws_error_kind(code) == kind


class TestRequestJson:
    async def test_returns_the_json_body(self):
        script = _Script(httpx.Response(200, json={"id": "cus_1"}))
        async with _client(script) as c:
            assert await outbound.request_json(c, "GET", f"{BASE}/c", error_code="X") == {"id": "cus_1"}

    async def test_no_content_is_none(self):
        script = _Script(httpx.Response(204))
        async with _client(script) as c:
            assert await outbound.request_json(c, "DELETE", f"{BASE}/c", error_code="X") is None

    async def test_empty_success_body_is_none(self):
        script = _Script(httpx.Response(200, text=" "))
        async with _client(script) as c:
            assert await outbound.request_json(c, "POST", f"{BASE}/c", error_code="X") is None

    async def test_non_json_success_body_is_unavailable(self):
        script = _Script(httpx.Response(200, content=b"<html>maintenance</html>"))
        async with _client(script) as c:
            with pytest.raises(outbound.GatewayUnavailable):
                await outbound.request_json(c, "GET", f"{BASE}/c", error_code="X")

    async def test_timeout_is_passed_to_the_request(self):
        script = _Script(httpx.Response(200, json={}))
        async with _client(script) as c:
            await outbound.request_json(c, "GET", f"{BASE}/c", error_code="X", timeout=5)
        assert script.requests[0].extensions["timeout"]["read"] == 5
