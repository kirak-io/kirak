# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Kirak runs as system only inside `with as_system():`, so the identity never outlives
the calls that need it. set_user_context() with the system identity is left in exactly one
place, on purpose (see ALLOWED)."""
import re
from pathlib import Path

import pytest

from kirak.core.context import as_system, get_user_context, set_user_context

PACKAGE = Path(__file__).parents[2] / "kirak"
# The payments webhook: after the gateway signature is verified, the rest of that gateway
# request (the after_webhook hooks) runs as system; dispatch runs those hooks after the
# operation returns, so it cannot be scoped there.
ALLOWED = {"payments/operations/webhook.py"}
UNSCOPED_SYSTEM = re.compile(r"set_user_context\([^)]*(SYSTEM|[\"']system[\"'])")


def test_no_unscoped_system_identity():
    found = [
        f"{path.relative_to(PACKAGE).as_posix()}:{number}"
        for path in PACKAGE.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if UNSCOPED_SYSTEM.search(line) and path.relative_to(PACKAGE).as_posix() not in ALLOWED
    ]
    assert found == [], "use `with as_system():` instead"


def test_as_system_restores_the_caller_also_on_error():
    set_user_context({"role": "user", "user_id": 7})
    try:
        with pytest.raises(RuntimeError):
            with as_system():
                assert get_user_context()["role"] == "system"
                raise RuntimeError("boom")
        assert get_user_context() == {"role": "user", "user_id": 7}
    finally:
        set_user_context(None)


@pytest.mark.parametrize("model_file,model,role,allowed", [
    # The scheduler routes run as their admin caller, no longer as system.
    ("scheduler/scheduler_models.json", "scheduler_jobs", "admin", True),
    ("scheduler/scheduler_models.json", "scheduler_jobs", "user", False),
    # Payment ownership checks read as the caller: a user reads only their own rows.
    ("payments/payments_models.json", "transactions", "user", True),
    # Any other role gets the same own-row rule; a guest has no user id, so NULL: no rows.
    ("payments/payments_models.json", "transactions", "support", True),
    ("payments/payments_models.json", "transactions", "guest", True),
])
def test_rules_that_replace_system(model_file, model, role, allowed):
    import json
    from kirak.core.access import AccessPolicyEngine
    config = json.loads((PACKAGE / model_file).read_text(encoding="utf-8"))[model]
    caller = {"role": role} if role == "guest" else {"role": role, "user_id": 7}
    ok, fragment, params, _ = AccessPolicyEngine.check_and_get_rls(config, "fetch", caller, None, 0)
    assert ok is allowed
    if model == "transactions" and allowed:
        assert "user_id" in fragment
        assert params == ([None] if role == "guest" else [7])
