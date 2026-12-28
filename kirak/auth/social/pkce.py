# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
PKCE code_verifier without storage.

social-core's PKCE backends create the verifier at /login and keep it in the session of that
request. Kirak keeps no session between /login and the callback (the OAuth `state` is a signed
token), so the callback would send no verifier and the provider would refuse the code. The
verifier is derived from the state and a secret instead: both requests compute the same one.
The secret keeps it out of reach of anyone who only sees the state in the authorize URL.
"""
from functools import lru_cache

from social_core.backends.oauth import BaseOAuth2PKCE

from kirak.core.oauth import derive_pkce_verifier

PKCE_KEY_SETTING = "KIRAK_PKCE_KEY"


class StatelessPkceVerifier:
    def _derived_verifier(self) -> str:
        try:
            key = self.strategy.get_setting(PKCE_KEY_SETTING)
        except KeyError:
            raise RuntimeError(f"{PKCE_KEY_SETTING} is not set: the PKCE verifier cannot be derived") from None
        state = self.strategy.session_get(f"{self.name}_state") or ""
        return derive_pkce_verifier(str(key), state)

    # social-core 6 passes the state, which keeps the verifier in its session transaction; here the
    # verifier does not depend on the session's transaction, so the state is not needed.
    def create_code_verifier(self, state=None) -> str:
        return self._derived_verifier()

    def get_code_verifier(self, state=None) -> str:
        # The mobile route puts the app's own verifier in the session.
        return self.strategy.session_get(f"{self.name}_code_verifier") or self._derived_verifier()


@lru_cache(maxsize=None)
def with_stateless_pkce(backend_cls: type) -> type:
    """The backend class, with the stateless verifier when it does PKCE."""
    if not issubclass(backend_cls, BaseOAuth2PKCE):
        return backend_cls
    return type(backend_cls.__name__, (StatelessPkceVerifier, backend_cls), {"__module__": backend_cls.__module__})
