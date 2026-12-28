# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Which social-core failures mean the provider is unreachable (a 502), as opposed to a refused
request (a 4xx). social-auth-core 6 reports both as AuthProviderError, told apart by code and status."""
import pytest
from social_core.exceptions import AuthCredentialError, AuthProviderError

from kirak.auth.social.errors import provider_unreachable


@pytest.mark.parametrize("code", ["connection_failed", "timeout", "tls_error", "unavailable"])
def test_transport_and_outage_codes_are_unreachable(code):
    assert provider_unreachable(AuthProviderError(None, code=code)) is True


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_5xx_answer_is_unreachable(status):
    assert provider_unreachable(AuthProviderError(None, code="http_error", status_code=status)) is True


def test_an_answer_without_a_status_is_unreachable():
    assert provider_unreachable(AuthProviderError(None)) is True


@pytest.mark.parametrize("status", [400, 401, 404])
def test_a_4xx_answer_is_a_refused_request(status):
    assert provider_unreachable(AuthProviderError(None, code="http_error", status_code=status)) is False


def test_rate_limiting_is_a_refused_request_not_an_outage():
    assert provider_unreachable(AuthProviderError(None, code="rate_limited", status_code=429)) is False


def test_other_social_errors_are_not_about_reachability():
    assert provider_unreachable(AuthCredentialError(None, code="credential_rejected")) is False
    assert provider_unreachable(RuntimeError("boom")) is False
