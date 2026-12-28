# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
OAuth state without a session transaction.

social-auth-core 6 starts each sign-in with a random state kept in a session transaction, and
checks the callback's state against that transaction. Kirak keeps no session between /login and
the callback: its `state` is an HMAC-signed token (kirak.core.oauth), verified before the backend
runs. So the backend takes the state Kirak gives it, and the callback compares the state it
receives with the one loaded into the session, which is the same value.
"""
import hmac
from functools import lru_cache

from social_core.backends.oauth import BaseOAuth2
from social_core.exceptions import AuthInputError, AuthSessionError


class StatelessState:
    def _uses_state(self) -> bool:
        return not self.ASSOCIATION_ONLY and bool(self.STATE_PARAMETER or self.REDIRECT_STATE)

    def get_or_create_state(self):
        if not self._uses_state():
            return super().get_or_create_state()
        return self.strategy.session_get(f"{self.name}_state")

    def validate_state(self):
        if not self._uses_state():
            return super().validate_state()
        request_state = self.get_request_state()
        if not request_state:
            raise AuthInputError(self, parameter="state", code="missing_parameter", stage="callback")
        session_state = self.get_session_state()
        if not isinstance(session_state, str) or not hmac.compare_digest(str(request_state), session_state):
            raise AuthSessionError(self, code="state_mismatch", stage="callback")
        return request_state


@lru_cache(maxsize=None)
def with_stateless_state(backend_cls: type) -> type:
    """The backend class, taking its OAuth state from the session Kirak loads."""
    if not issubclass(backend_cls, BaseOAuth2):
        return backend_cls
    return type(backend_cls.__name__, (StatelessState, backend_cls), {"__module__": backend_cls.__module__})
