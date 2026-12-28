# SPDX-License-Identifier: Apache-2.0
"""user_context(): the identity is set for the block only, and restored also on error."""
import pytest

from kirak.core.context import get_user_context, set_user_context, user_context

ALICE = {"role": "user", "user_id": 1}


def test_restores_the_previous_identity():
    token = set_user_context({"role": "guest"})
    with user_context(ALICE):
        assert get_user_context() == ALICE
    assert get_user_context() == {"role": "guest"}
    set_user_context(None)
    del token


def test_restores_on_error():
    with pytest.raises(RuntimeError):
        with user_context(ALICE):
            raise RuntimeError("boom")
    assert get_user_context() is None
