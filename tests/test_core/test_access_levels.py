# SPDX-License-Identifier: Apache-2.0
"""kirak/core/access_levels.py: who may use an agent or an MCP server with a given access level."""
import pytest

from kirak.core.access_levels import (
    ADMIN_ROLE_REQUIRED, AUTHENTICATION_REQUIRED, SYSTEM_ROLE_REQUIRED, access_denial, caller_role,
)

GUEST = {"role": "guest"}
USER = {"role": "user", "user_id": 1}
ADMIN = {"role": "admin"}
SUPERADMIN = {"role": "superadmin"}
SYSTEM = {"role": "system"}


@pytest.mark.parametrize("level, caller, expected", [
    ("Guest", None, None), ("Guest", GUEST, None), ("Guest", USER, None),
    ("User", None, AUTHENTICATION_REQUIRED), ("User", GUEST, AUTHENTICATION_REQUIRED), ("User", {}, AUTHENTICATION_REQUIRED),
    ("User", USER, None), ("User", ADMIN, None),
    ("Admin", GUEST, AUTHENTICATION_REQUIRED), ("Admin", USER, ADMIN_ROLE_REQUIRED),
    ("Admin", ADMIN, None), ("Admin", SYSTEM, None),
    ("Admin", SUPERADMIN, ADMIN_ROLE_REQUIRED),  # removed from the admin roles; not an admin
    ("System", USER, SYSTEM_ROLE_REQUIRED), ("System", ADMIN, SYSTEM_ROLE_REQUIRED), ("System", SYSTEM, None),
])
def test_access_denial(level, caller, expected):
    assert access_denial(level, caller) == expected


def test_caller_role_reads_the_auth_envelope_too():
    assert caller_role({"data": {"role": "admin"}}) == "admin"
    assert caller_role({"role": "user"}) == "user"
    assert caller_role(None) == "" and caller_role("x") == ""
