# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A system call (a job, a webhook hook, as_system()) whose access rule has a condition it
can never meet is refused like a role with no rule.

The system identity has no user_id or other claims, so a condition such as "owner_id = {user_id}"
compares with NULL and matches no row. Before, such a call answered 200 having read or changed
nothing, while a model with no rule for system answered 403.
"""
import pytest

from kirak.core.access import AccessPolicyEngine
from kirak.core.context import SYSTEM_USER

OWNER = "owner_id = {user_id}"
FILTERING = ["fetch", "search", "count", "exists", "update", "upsert", "delete", "destroy", "restore"]


def _check(rules, operation="fetch", caller=SYSTEM_USER):
    return AccessPolicyEngine.check_and_get_rls({"access": {operation: rules}}, operation, dict(caller))


@pytest.mark.parametrize("operation", FILTERING)
def test_system_is_refused_by_a_condition_it_cannot_meet(operation):
    allowed, fragment, params, _ = _check([{"role": "*", "condition": OWNER}], operation)
    assert allowed is False
    # A caller that reads only the fragment still gets the restriction, never an open query.
    assert fragment and params == [None]


@pytest.mark.parametrize("condition", [
    "owner_id = {user_id} AND status = 1",
    "owner_id = {user_id} OR team_id = {tenant_id}",
    "owner_id != {user_id}",
])
def test_every_branch_that_needs_a_claim_counts(condition):
    assert _check([{"role": "*", "condition": condition}])[0] is False


@pytest.mark.parametrize("condition", [
    "user_id = {user_id} OR user_id IS NULL",  # rows without an owner
    "status = 1",
    "owner_id IS NULL",
    "kind = {role}",  # system has a role
])
def test_a_condition_system_can_meet_still_applies(condition):
    allowed, fragment, _, _ = _check([{"role": "*", "condition": condition}])
    assert allowed is True and fragment


def test_an_explicit_system_rule_is_used():
    rules = [{"role": "*", "condition": OWNER}, {"role": "system"}]
    assert _check(rules) == (True, None, [], 0)


def test_an_explicit_system_rule_it_cannot_meet_is_refused_too():
    assert _check([{"role": "system", "condition": OWNER}])[0] is False


def test_create_is_unchanged():
    """Create pins the condition's columns on the new row instead of filtering existing ones."""
    assert _check([{"role": "*", "condition": OWNER}], "create")[0] is True


@pytest.mark.parametrize("caller", [{"role": "user", "user_id": 7}, {"role": "guest"}])
def test_other_callers_are_unchanged(caller):
    allowed, fragment, params, _ = _check([{"role": "*", "condition": OWNER}], caller=caller)
    assert allowed is True and fragment and params == [caller.get("user_id")]
