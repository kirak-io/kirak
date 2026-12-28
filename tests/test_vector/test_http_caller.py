# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Vector is given the auth module, so a call made while handling a request runs as the
request's caller (the documented app-route pattern), not as guest."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.auth.utils.jwt import generate_access_token
from kirak.core.context import set_request_context
from kirak.core.exceptions import AuthenticationError, KirakException
from kirak.vector import Vector


def _request(headers):
    r = MagicMock()
    r.state.kirak_oauth_tokens = None
    r.headers = MagicMock()
    r.headers.get = lambda k, default="": headers.get(k.lower(), default)
    r.cookies = {}
    return r


def _vector():
    return Vector(auth=SimpleNamespace(logger=MagicMock(), kirak=None, config=SimpleNamespace(cookie_name=None)))


async def test_a_signed_in_request_reaches_the_operation():
    token = generate_access_token({"id": 7, "email": "u@x", "role": "user"})
    set_request_context(_request({"authorization": f"Bearer {token}"}))
    try:
        with pytest.raises(KirakException) as exc:  # past the sign-in check, then "text" is missing
            await _vector().embed({"other": 1})
        assert not isinstance(exc.value, AuthenticationError)
    finally:
        set_request_context(None)


async def test_a_request_without_a_credential_is_refused():
    set_request_context(_request({}))
    try:
        with pytest.raises(AuthenticationError):
            await _vector().embed({"text": "x"})
    finally:
        set_request_context(None)
