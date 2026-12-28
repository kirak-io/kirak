"""POST /auth/login answers a 400, not a 500, when the email is not a string."""
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from kirak.core.exceptions import ValidationError
from tests.test_auth.test_route_client_info import _app, _no_rate_limit


@pytest.mark.parametrize("email", [5, ["a@b.com"], {"a": 1}])
async def test_an_email_that_is_not_a_string_is_a_validation_error(monkeypatch, email):
    app, seen = _app(monkeypatch)
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with pytest.raises(ValidationError) as ei:
                await client.post("/auth/login", json={"email": email, "password": "x"})
    assert ei.value.message == "email must be a string"
    assert "login" not in seen


async def test_a_null_email_is_a_missing_email(monkeypatch):
    app, seen = _app(monkeypatch)
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with pytest.raises(ValidationError) as ei:
                await client.post("/auth/login", json={"email": None, "password": "x"})
    # The catalog spec check (OPS-VAL): email is required, so null is missing.
    assert ei.value.details["fields"] == [{"field": "email", "code": "required", "message": "'email' is required"}]
    assert "login" not in seen
