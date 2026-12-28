# SPDX-License-Identifier: Apache-2.0
"""The HTTP routes add the caller's IP and User-Agent to the operation's params, so every operation a route
fills them for must declare them: a strict param check answers 400 for an undeclared key, which made
GET /auth/<provider>/login fail for every provider."""
import pytest

from kirak.catalog.assemble import find_operation
from kirak.core.param_check import param_errors

OPERATIONS = ["login", "refresh_token", "social_login", "social_callback", "social_mobile_auth",
              "social_exchange_code", "verify_otp"]


@pytest.mark.parametrize("name", OPERATIONS)
def test_the_operation_accepts_what_its_route_adds(name):
    spec = find_operation(f"auth.{name}")
    assert spec is not None
    params = {"ip_address": "203.0.113.7", "user_agent": "Mozilla/5.0"}
    unknown = [e for e in param_errors(spec, params) if e["code"] == "unknown"]
    assert unknown == []


def test_social_login_with_a_provider_and_client_info_is_valid():
    spec = find_operation("auth.social_login")
    params = {"provider": "github", "platform": "web", "ip_address": "203.0.113.7", "user_agent": "Mozilla/5.0"}
    assert param_errors(spec, params) == []


def test_the_routes_that_add_client_info_declare_it_as_filled():
    """The OpenAPI page must not ask the client for what the route fills in."""
    import re
    import pathlib

    source = pathlib.Path("kirak/auth/router.py").read_text(encoding="utf-8")
    for name in OPERATIONS:
        match = re.search(rf'route_operation\("auth\.{name}"([^)]*)\)', source)
        assert match, name
        assert '"ip_address"' in match.group(1) and '"user_agent"' in match.group(1), name
