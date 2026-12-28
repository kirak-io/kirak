# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
OpenID Connect nonce without storage.

social-core's OpenID Connect backends send a random nonce and remember it in storage for the
callback. Kirak keeps no sign-in state on the server (the OAuth `state` is a signed token), so
the nonce is derived from that state instead: the callback recomputes it from its own `state`
and compares it with the ID token's `nonce` claim.
"""
import hashlib
import hmac
from functools import lru_cache
from types import SimpleNamespace
from typing import Any, Optional

from social_core.backends.open_id_connect import OpenIdConnectAuth

_NONCE_PREFIX = "kirak-oidc-nonce:"


def _nonce_for(state: str) -> str:
    return hashlib.sha256(f"{_NONCE_PREFIX}{state}".encode()).hexdigest()


class StatelessNonce:
    def get_and_store_nonce(self, url: str, state: Optional[str]) -> str:
        return _nonce_for(state or "")

    def _store_session_nonce(self, state: Optional[str], nonce: str) -> None:
        """Nothing is stored: the callback derives the same nonce from its state."""

    def validate_claims(self, id_token) -> None:
        # social-core 6 expects the nonce in the state's session transaction; this one is derived.
        state = self.data.get("state") or ""
        self._oauth2_transaction = {"state": state, "oidc_nonce": _nonce_for(state) if state else ""}
        super().validate_claims(id_token)

    def get_nonce(self, nonce: str) -> Optional[Any]:
        state = self.data.get("state")
        if not state or not hmac.compare_digest(str(nonce), _nonce_for(state)):
            return None
        return SimpleNamespace(id=nonce, assoc_type=state)

    def remove_nonce(self, nonce_id: Any) -> None:
        """Nothing is stored, so there is nothing to remove."""


@lru_cache(maxsize=None)
def with_stateless_nonce(backend_cls: type) -> type:
    """The backend class, with the stateless nonce when it is an OpenID Connect backend."""
    if not issubclass(backend_cls, OpenIdConnectAuth):
        return backend_cls
    return type(backend_cls.__name__, (StatelessNonce, backend_cls), {"__module__": backend_cls.__module__})
