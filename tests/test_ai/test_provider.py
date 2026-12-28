# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/ai/provider.py -- provider error mapping and install hints."""

import httpx
import pytest

from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

from kirak.ai.provider import install_hint_for_import_error, to_kirak_error

_SECRET = "sk-ant-REALKEY123456"


class TestProviderErrorMapping:
    def test_http_401_maps_to_502_without_leaking_body(self):
        """A provider 401 is Kirak's own key misconfig, not the caller's auth -> 502,
        and the raw body (which can echo the key) must not reach the client."""
        exc = ModelHTTPError(status_code=401, model_name="anthropic:claude",
                             body=f"invalid x-api-key: {_SECRET}")
        err = to_kirak_error(exc, "anthropic:claude")
        assert err.status_code == 502
        assert err.code == "AI_PROVIDER_ERROR"
        assert _SECRET not in err.message
        assert "body" not in err.message.lower()

    def test_http_403_maps_to_502(self):
        exc = ModelHTTPError(status_code=403, model_name="m", body="forbidden")
        err = to_kirak_error(exc, "m")
        assert err.status_code == 502
        assert err.code == "AI_PROVIDER_ERROR"

    def test_http_429_maps_to_429_with_retry_after(self):
        exc = ModelHTTPError(status_code=429, model_name="m", body="slow down",
                             headers={"Retry-After": "30"})
        err = to_kirak_error(exc, "m")
        assert err.status_code == 429
        assert err.code == "AI_RATE_LIMITED"
        assert err.details.get("retry_after") == "30"

    def test_http_500_maps_to_502(self):
        exc = ModelHTTPError(status_code=500, model_name="m", body="oops")
        err = to_kirak_error(exc, "m")
        assert err.status_code == 502
        assert err.code == "AI_PROVIDER_ERROR"

    def test_timeout_maps_to_504(self):
        """A hung provider surfaces as ModelAPIError caused by httpx.ReadTimeout."""
        try:
            raise httpx.ReadTimeout("read timed out")
        except httpx.ReadTimeout as cause:
            exc = ModelAPIError(model_name="m", message="request failed")
            exc.__cause__ = cause
        err = to_kirak_error(exc, "m")
        assert err.status_code == 504
        assert err.code == "AI_TIMEOUT_ERROR"

    def test_connection_error_maps_to_502(self):
        exc = ModelAPIError(model_name="m", message="connection refused")
        err = to_kirak_error(exc, "m")
        assert err.status_code == 502
        assert err.code == "AI_PROVIDER_UNAVAILABLE"

    def test_non_provider_exception_returns_none(self):
        """A non-provider error is left for the caller's own handling."""
        assert to_kirak_error(ValueError("x"), "m") is None


class TestInstallHint:
    def test_missing_extra_names_kirak_extra(self):
        exc = ImportError(
            'Please install the `anthropic` package to use the Anthropic provider, '
            'you can use the `anthropic` optional group -- '
            'pip install "pydantic-ai-slim[anthropic]"'
        )
        hint = install_hint_for_import_error(exc)
        assert hint is not None
        assert 'pip install "kirak[ai-anthropic]"' in hint
        assert "pydantic-ai-slim" not in hint

    def test_unrelated_import_error_returns_none(self):
        assert install_hint_for_import_error(ImportError("no module named foo")) is None
