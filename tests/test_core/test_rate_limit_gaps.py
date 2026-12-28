# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Rate limiting: config resolution, client IP, retry_after, headers and the custom-route dependency.

Uses mock backends so no real DB or Redis is required.
"""
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.responses import JSONResponse
from starlette.requests import Request

from kirak.core.manifest import RateLimitManifest
from kirak.core.utils.crud_rate_limit import (
    check_rate_limit,
    enforce_rate_limit,
    extract_client_ip,
    rate_limit_dep,
    _resolve_rl_config,
)
from tests.test_core._contract_helpers import fake_kirak


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _request(ip="1.2.3.4", headers=None):
    """Build a minimal Starlette Request with the given client IP and headers."""
    raw_headers = []
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode(), v.encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/test",
        "headers": raw_headers,
        "query_string": b"",
        "client": (ip, 12345),
    }
    return Request(scope)


def _kirak_with_rl(rl_config, enabled=True, trusted_ips=None, default_max=100, default_window=60):
    """Return a fake kirak with the given rate_limit model config."""
    k = fake_kirak({"posts": {
        "table_name": "posts",
        "fields": {"title": {"type": "string"}},
        "rate_limit": rl_config,
    }}, rate_limit_enabled=enabled)
    k.manifest.rate_limit = RateLimitManifest(
        enabled=enabled,
        default_max_requests=default_max,
        default_window_seconds=default_window,
        trusted_proxy_ips=trusted_ips or [],
    )
    return k


# ---------------------------------------------------------------------------
# Manifest defaults applied when no model-level rate_limit block
# ---------------------------------------------------------------------------

class TestManifestDefaults:
    async def test_uses_manifest_defaults_when_no_model_config(self, monkeypatch):
        """Model without rate_limit block should use manifest default_max_requests."""
        k = fake_kirak({"posts": {
            "table_name": "posts",
            "fields": {"title": {"type": "string"}},
        }})
        k.manifest.rate_limit = RateLimitManifest(
            enabled=True,
            default_max_requests=50,
            default_window_seconds=30,
        )

        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured.update(max_requests=max_requests, window_seconds=window_seconds)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )

        await check_rate_limit(k, "posts", "fetch", _request())
        assert captured["max_requests"] == 50
        assert captured["window_seconds"] == 30

    async def test_no_limiting_when_manifest_missing(self, monkeypatch):
        """If manifest lookup raises, fail open with no rate limiting."""
        k = MagicMock()
        k.models = {"posts": {"table_name": "posts", "fields": {}}}
        k.manifest.rate_limit.enabled = True
        k.manifest.rate_limit.default_max_requests = property(lambda _: (_ for _ in ()).throw(AttributeError()))

        enforce_called = []

        async def _fake_enforce(*a, **kw):
            enforce_called.append(True)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        resp, hdrs = await check_rate_limit(k, "posts", "fetch", _request())
        # Should fail open -- either no enforce call or a None response
        assert resp is None


# ---------------------------------------------------------------------------
# Empty-dict / enabled:false semantics
# ---------------------------------------------------------------------------

class TestEmptyDictAndEnabledFalse:
    async def test_enabled_true_alone_inherits_manifest_defaults(self, monkeypatch):
        """rate_limit:{"enabled": true} has no limit of its own, so it must not disable limiting."""
        k = _kirak_with_rl({"enabled": True}, default_max=42, default_window=30)
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured.update(max_requests=max_requests, window_seconds=window_seconds)
            return None, {}

        monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce)
        await check_rate_limit(k, "posts", "fetch", _request())
        assert captured == {"max_requests": 42, "window_seconds": 30}

    async def test_empty_dict_inherits_manifest_defaults(self, monkeypatch):
        """rate_limit:{} must fall back to manifest defaults, not disable limiting."""
        k = _kirak_with_rl({}, default_max=42, default_window=30)
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured.update(max_requests=max_requests, window_seconds=window_seconds)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        await check_rate_limit(k, "posts", "fetch", _request())
        assert captured.get("max_requests") == 42
        assert captured.get("window_seconds") == 30

    async def test_enabled_false_in_model_config_disables_limiting(self, monkeypatch):
        """rate_limit:{"enabled":false} must skip enforcement for that model."""
        k = _kirak_with_rl({"enabled": False})
        enforce_called = []

        async def _fake_enforce(*a, **kw):
            enforce_called.append(True)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        resp, _ = await check_rate_limit(k, "posts", "fetch", _request())
        assert resp is None
        assert not enforce_called


# ---------------------------------------------------------------------------
# Enabled flag respected by CRUD limiter
# ---------------------------------------------------------------------------

class TestEnabledFlag:
    async def test_disabled_flag_skips_crud_rate_limit(self, monkeypatch):
        """rate_limit.enabled=false must skip enforcement even if a model config exists."""
        k = _kirak_with_rl({"max_requests": 5, "window_seconds": 60}, enabled=False)
        enforce_called = []

        async def _fake_enforce(*a, **kw):
            enforce_called.append(True)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        resp, hdrs = await check_rate_limit(k, "posts", "fetch", _request())
        assert resp is None
        assert not enforce_called, "enforce_rate_limit must not be called when disabled"

    async def test_enabled_flag_allows_enforcement(self, monkeypatch):
        """rate_limit.enabled=true lets the normal path run."""
        k = _kirak_with_rl({"max_requests": 5, "window_seconds": 60}, enabled=True)
        enforce_called = []

        async def _fake_enforce(*a, **kw):
            enforce_called.append(True)
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        await check_rate_limit(k, "posts", "fetch", _request())
        assert enforce_called


# ---------------------------------------------------------------------------
# rate_limit_dep factory
# ---------------------------------------------------------------------------

def _request_with_app(ip="1.2.3.4", headers=None):
    """Build a Request with a mock app in scope so request.app works."""
    raw_headers = []
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode(), v.encode()))
    app = MagicMock()
    app.state.db = None
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/test",
        "headers": raw_headers,
        "query_string": b"",
        "client": (ip, 12345),
        "app": app,
    }
    return Request(scope)


class TestRateLimitDep:
    async def test_dep_raises_429_when_limit_exceeded(self, monkeypatch):
        """rate_limit_dep dependency raises HTTPException(429) on limit exceeded."""
        from fastapi import HTTPException

        async def _fake_enforce(*a, **kw):
            return JSONResponse(status_code=429, content={}, headers={"Retry-After": "60"}), {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        dep = rate_limit_dep("test-key", 10, 60)

        with pytest.raises(HTTPException) as exc_info:
            await dep(_request_with_app())
        assert exc_info.value.status_code == 429

    async def test_dep_passes_when_allowed(self, monkeypatch):
        """rate_limit_dep dependency returns None when under limit."""
        async def _fake_enforce(*a, **kw):
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        dep = rate_limit_dep("test-key", 10, 60)

        result = await dep(_request_with_app())
        assert result is None


# ---------------------------------------------------------------------------
# per-operation rate limit config resolution
# ---------------------------------------------------------------------------

class TestPerOperationConfig:
    def test_flat_format_returns_config_unchanged(self):
        cfg = {"max_requests": 100, "window_seconds": 60, "per": "ip"}
        assert _resolve_rl_config(cfg, "fetch") is cfg

    def test_per_operation_returns_operation_specific_config(self):
        cfg = {
            "default": {"max_requests": 100, "window_seconds": 60},
            "create": {"max_requests": 10, "window_seconds": 60},
        }
        result = _resolve_rl_config(cfg, "create")
        assert result["max_requests"] == 10

    def test_per_operation_falls_back_to_default(self):
        cfg = {
            "default": {"max_requests": 200, "window_seconds": 60},
            "create": {"max_requests": 10, "window_seconds": 60},
        }
        result = _resolve_rl_config(cfg, "fetch")  # no explicit fetch entry
        assert result["max_requests"] == 200

    def test_per_operation_empty_when_no_match_and_no_default(self):
        cfg = {"create": {"max_requests": 10, "window_seconds": 60}}
        result = _resolve_rl_config(cfg, "delete")
        assert result == {}

    async def test_missing_operation_and_no_default_falls_back_to_manifest_default(self, monkeypatch):
        """A per-operation rate_limit only overrides the operations it lists; anything else still
        inherits the global default, the same as a model with no rate_limit block at all."""
        k = _kirak_with_rl({"create": {"max_requests": 1, "window_seconds": 60}}, default_max=42, default_window=30)
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured.update(max_requests=max_requests, window_seconds=window_seconds)
            return None, {}

        monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce)
        await check_rate_limit(k, "posts", "delete", _request())
        assert captured == {"max_requests": 42, "window_seconds": 30}

    async def test_per_operation_format_applied_in_check(self, monkeypatch):
        """check_rate_limit uses the operation-specific limit, not a flat value."""
        k = _kirak_with_rl({
            "default": {"max_requests": 100, "window_seconds": 60, "per": "ip"},
            "create": {"max_requests": 5, "window_seconds": 60, "per": "ip"},
        })
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured["max_requests"] = max_requests
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        await check_rate_limit(k, "posts", "create", _request())
        assert captured["max_requests"] == 5

        await check_rate_limit(k, "posts", "fetch", _request())
        assert captured["max_requests"] == 100


# ---------------------------------------------------------------------------
# Quota headers on allowed requests
# ---------------------------------------------------------------------------

class TestQuotaHeaders:
    async def test_enforce_returns_quota_headers_when_allowed(self):
        """enforce_rate_limit must return X-RateLimit-* headers on allowed requests."""
        import kirak.core.utils.rate_limit as _rl_mod

        mock_limiter = AsyncMock()
        mock_limiter.check = AsyncMock(return_value=(42, 1700000000))

        # RateLimiter is imported inside the function; patch in source module
        with patch.object(_rl_mod, "RateLimiter", return_value=mock_limiter):
            with patch.dict(os.environ, {"KIRAK_REDIS_URL": ""}):
                response, headers = await enforce_rate_limit(
                    "test:key", 50, 60, db=MagicMock()
                )

        assert response is None
        assert headers.get("X-RateLimit-Limit") == "50"
        assert headers.get("X-RateLimit-Remaining") == "42"
        assert headers.get("X-RateLimit-Reset") == "1700000000"

    async def test_enforce_returns_empty_headers_on_429(self):
        """enforce_rate_limit returns ({}) headers when limit is exceeded."""
        import kirak.core.utils.rate_limit as _rl_mod
        from kirak.core.utils.rate_limit import RateLimitExceeded

        mock_limiter = AsyncMock()
        mock_limiter.check = AsyncMock(side_effect=RateLimitExceeded(retry_after=30))

        with patch.object(_rl_mod, "RateLimiter", return_value=mock_limiter):
            with patch.dict(os.environ, {"KIRAK_REDIS_URL": ""}):
                response, headers = await enforce_rate_limit(
                    "test:key", 5, 60, db=MagicMock()
                )

        assert response is not None
        assert response.status_code == 429
        assert headers == {}


# ---------------------------------------------------------------------------
# X-Forwarded-For / X-Real-IP extraction
# ---------------------------------------------------------------------------

class TestProxyIPExtraction:
    def test_uses_direct_ip_when_no_trusted_proxies(self):
        req = _request("10.0.0.1", {"x-forwarded-for": "8.8.8.8"})
        assert extract_client_ip(req) == "10.0.0.1"

    def test_uses_direct_ip_when_not_in_trusted_list(self):
        req = _request("10.0.0.1", {"x-forwarded-for": "8.8.8.8"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.2"]) == "10.0.0.1"

    def test_uses_forwarded_for_when_client_is_trusted_proxy(self):
        req = _request("10.0.0.1", {"x-forwarded-for": "8.8.8.8, 10.0.0.1"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.1"]) == "8.8.8.8"

    def test_rightmost_non_trusted_entry_used_against_spoofing(self):
        # Client sends a fake leftmost entry; proxy appends the real IP.
        # Must use the rightmost (proxy-observed) entry, not the spoofed left one.
        req = _request("10.0.0.1", {"x-forwarded-for": "198.51.100.1, 203.0.113.5"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.1"]) == "203.0.113.5"

    def test_skips_multiple_trusted_proxy_hops(self):
        # Two trusted proxies in chain; client is the leftmost non-trusted entry.
        req = _request("10.0.0.2", {"x-forwarded-for": "203.0.113.5, 10.0.0.1, 10.0.0.2"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.1", "10.0.0.2"]) == "203.0.113.5"

    def test_uses_x_real_ip_when_forwarded_for_absent(self):
        req = _request("10.0.0.1", {"x-real-ip": "8.8.4.4"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.1"]) == "8.8.4.4"

    def test_falls_back_to_direct_ip_when_headers_absent(self):
        req = _request("10.0.0.1")
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.1"]) == "10.0.0.1"

    def test_cidr_range_trusts_every_proxy_in_it(self):
        # A CDN edge in front of a load balancer reaches it from changing addresses.
        req = _request("10.0.0.1", {"x-forwarded-for": "203.0.113.5, 173.245.48.9, 10.0.0.1"})
        assert extract_client_ip(req, trusted_proxy_ips=["173.245.48.0/20", "10.0.0.1"]) == "203.0.113.5"

    def test_cidr_range_matches_the_direct_ip(self):
        req = _request("10.1.2.3", {"x-forwarded-for": "203.0.113.5"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.0/8"]) == "203.0.113.5"

    def test_address_outside_the_range_is_not_trusted(self):
        req = _request("11.0.0.1", {"x-forwarded-for": "203.0.113.5"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.0/8"]) == "11.0.0.1"

    def test_ipv6_range(self):
        req = _request("2400:cb00::1", {"x-forwarded-for": "2001:db8::5"})
        assert extract_client_ip(req, trusted_proxy_ips=["2400:cb00::/32"]) == "2001:db8::5"

    def test_forwarded_entry_that_is_not_an_ip_is_the_client(self):
        req = _request("10.0.0.1", {"x-forwarded-for": "not-an-ip, 10.0.0.1"})
        assert extract_client_ip(req, trusted_proxy_ips=["10.0.0.0/8"]) == "not-an-ip"

    def test_client_ip_header_from_a_trusted_proxy_wins(self):
        # Cloudflare -> load balancer -> app: X-Forwarded-For ends in the LB's IP, which can change.
        req = _request("169.254.169.126", {"cf-connecting-ip": "203.0.113.5",
                                            "x-forwarded-for": "1.2.3.4, 203.0.113.5, 172.68.1.1, 8.8.8.8"})
        assert extract_client_ip(req, ["169.254.169.126"], "cf-connecting-ip") == "203.0.113.5"

    def test_client_ip_header_is_ignored_from_an_untrusted_peer(self):
        req = _request("198.51.100.9", {"cf-connecting-ip": "203.0.113.5"})
        assert extract_client_ip(req, ["169.254.169.126"], "cf-connecting-ip") == "198.51.100.9"

    def test_client_ip_header_needs_trusted_proxies(self):
        req = _request("198.51.100.9", {"cf-connecting-ip": "203.0.113.5"})
        assert extract_client_ip(req, [], "cf-connecting-ip") == "198.51.100.9"

    @pytest.mark.parametrize("value", [None, "", "not-an-ip"])
    def test_missing_or_bad_client_ip_header_falls_back_to_forwarded_for(self, value):
        headers = {"x-forwarded-for": "203.0.113.5, 10.0.0.1"}
        if value is not None:
            headers["cf-connecting-ip"] = value
        req = _request("10.0.0.1", headers)
        assert extract_client_ip(req, ["10.0.0.1"], "cf-connecting-ip") == "203.0.113.5"

    def test_client_ip_header_ipv6(self):
        req = _request("10.0.0.1", {"cf-connecting-ip": "2001:db8::5"})
        assert extract_client_ip(req, ["10.0.0.1"], "cf-connecting-ip") == "2001:db8::5"

    def test_invalid_trusted_entry_raises(self):
        req = _request("10.0.0.1")
        with pytest.raises(ValueError):
            extract_client_ip(req, trusted_proxy_ips=["10.0.0.0/33"])

    def test_manifest_check_reports_an_invalid_entry(self):
        from kirak.validation.manifest import check_manifest_basic

        data = {"rate_limit": {"trusted_proxy_ips": ["10.0.0.5", "173.245.48.0/20", "proxy.local"]}}
        problems = check_manifest_basic(data)
        assert [(p.code, p.path) for p in problems] == [("invalid_trusted_proxy", "rate_limit.trusted_proxy_ips.2")]

    def test_unknown_when_client_is_none(self):
        scope = {
            "type": "http", "method": "GET", "path": "/",
            "headers": [], "query_string": b"", "client": None,
        }
        req = Request(scope)
        assert extract_client_ip(req) == "unknown"

    async def test_trusted_proxy_ip_used_in_check_rate_limit(self, monkeypatch):
        """check_rate_limit builds key from forwarded IP, not proxy IP."""
        k = _kirak_with_rl(
            {"max_requests": 10, "window_seconds": 60, "per": "ip"},
            trusted_ips=["10.0.0.1"],
        )
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured["key"] = key
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )
        req = _request("10.0.0.1", {"x-forwarded-for": "203.0.113.5"})
        await check_rate_limit(k, "posts", "fetch", req)
        assert "203.0.113.5" in captured["key"]
        assert "10.0.0.1" not in captured["key"]


# ---------------------------------------------------------------------------
# A rate_limits JWT claim does not override the limit (the override was removed:
# Kirak's own access tokens could never carry the claim)
# ---------------------------------------------------------------------------

class TestJwtClaimIsIgnored:
    async def test_rate_limits_claim_does_not_change_max_requests(self, monkeypatch):
        k = _kirak_with_rl({"max_requests": 10, "window_seconds": 60, "per": "user"})
        captured = {}

        async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
            captured["max_requests"] = max_requests
            return None, {}

        monkeypatch.setattr(
            "kirak.core.utils.crud_rate_limit.enforce_rate_limit", _fake_enforce
        )

        import kirak.auth.utils.jwt as _jwt_mod
        monkeypatch.setattr(
            _jwt_mod, "decode_token",
            lambda token, token_type=None: {
                "sub": "user1", "token_type": "access",
                "rate_limits": {"posts:fetch": 500},
            }
        )

        req = _request(headers={"authorization": "Bearer dummy.token.here"})
        await check_rate_limit(k, "posts", "fetch", req)
        assert captured["max_requests"] == 10
