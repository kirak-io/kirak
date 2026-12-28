# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
KirakStorage -- the storage social-core asks for during the provider part of a sign-in.

Kirak's pipeline (pipeline.py) ends before any step that reads or writes accounts, and the
account work is async code in accounts.py, so nothing here touches the database:

- user: KirakSocialUser answers "no link stored" (social-core's Vend backend asks, to migrate
  uids of older social-core versions, which Kirak never stored) and refuses writes.
- nonce, code, partial: in-memory, for backends that use them (Discourse nonces; the email
  and partial pipelines are not used).
- association: a stub (OpenID 2 associations; OAuth 2 backends do not use them).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Type

from social_core.storage import (
    AssociationMixin,
    BaseStorage,
    CodeMixin,
    NonceMixin,
    PartialMixin,
    UserMixin,
)

_ACCOUNTS_ELSEWHERE = "Kirak links social accounts in kirak.auth.social.accounts, after the provider part"


# ---------------------------------------------------------------------------
# KirakSocialUser -- no account access from inside social-core
# ---------------------------------------------------------------------------

class KirakSocialUser(UserMixin):
    """social-core's account interface, without accounts: lookups find nothing, writes fail."""

    @classmethod
    def get_user(cls, pk: Any) -> None:
        return None

    @classmethod
    def get_users_by_email(cls, email: str) -> List[Any]:
        return []

    @classmethod
    def get_social_auth(cls, provider: str, uid: str) -> None:
        return None

    @classmethod
    def get_social_auth_for_user(cls, user: Any, provider: Optional[str] = None, id: Optional[int] = None) -> List[Any]:
        return []

    @classmethod
    def user_exists(cls, *args: Any, **kwargs: Any) -> bool:
        return False

    @classmethod
    def create_user(cls, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(_ACCOUNTS_ELSEWHERE)

    @classmethod
    def create_social_auth(cls, user: Any, uid: str, provider: str) -> Any:
        raise NotImplementedError(_ACCOUNTS_ELSEWHERE)

    @classmethod
    def disconnect(cls, entry: Any) -> None:
        raise NotImplementedError(_ACCOUNTS_ELSEWHERE)

    @classmethod
    def changed(cls, user: Any) -> None:
        raise NotImplementedError(_ACCOUNTS_ELSEWHERE)

    @classmethod
    def allowed_to_disconnect(cls, user: Any, backend_name: str, association_id: Any = None) -> bool:
        return False

    @classmethod
    def get_username(cls, user: Any) -> str:
        return ""

    @classmethod
    def user_model(cls) -> Type[dict]:
        return dict

    @classmethod
    def username_max_length(cls) -> int:
        return 255


# ---------------------------------------------------------------------------
# KirakNonce -- in-memory nonce storage
# ---------------------------------------------------------------------------

_nonces: Dict[str, Any] = {}


class KirakNonce(NonceMixin):
    server_url: str = ""
    timestamp: int = 0
    salt: str = ""

    def __init__(self, server_url: str = "", timestamp: int = 0, salt: str = "") -> None:
        self.server_url = server_url
        self.timestamp = timestamp
        self.salt = salt

    @classmethod
    def use(cls, server_url: str, timestamp: Any, salt: str) -> "KirakNonce":
        key = f"{server_url}:{timestamp}:{salt}"
        obj = cls(server_url, int(timestamp), salt)
        _nonces[key] = obj
        return obj

    @classmethod
    def get(cls, server_url: str, salt: str) -> Optional["KirakNonce"]:
        for key, obj in list(_nonces.items()):
            if obj.server_url == server_url and obj.salt == salt:
                return obj
        return None

    @classmethod
    def delete(cls, nonce: "KirakNonce") -> None:
        key = f"{nonce.server_url}:{nonce.timestamp}:{nonce.salt}"
        _nonces.pop(key, None)


# ---------------------------------------------------------------------------
# KirakCode -- in-memory email verification code (used by email pipeline)
# ---------------------------------------------------------------------------

_codes: Dict[str, Any] = {}


class KirakCode(CodeMixin):
    email: str = ""
    code: str = ""
    verified: bool = False

    def __init__(self) -> None:
        self.email = ""
        self.code = ""
        self.verified = False

    def save(self) -> None:
        _codes[self.code] = self

    @classmethod
    def get_code(cls, code: str) -> Optional["KirakCode"]:
        return _codes.get(code)


# ---------------------------------------------------------------------------
# KirakPartial -- in-memory partial pipeline state
# ---------------------------------------------------------------------------

_partials: Dict[str, Any] = {}


class KirakPartial(PartialMixin):
    token: str = ""
    data: Dict[str, Any] = {}
    next_step: int = 0
    backend: str = ""

    def __init__(self) -> None:
        self.token = ""
        self.data = {}
        self.next_step = 0
        self.backend = ""

    def save(self) -> None:
        _partials[self.token] = self

    @classmethod
    def load(cls, token: str) -> Optional["KirakPartial"]:
        return _partials.get(token)

    @classmethod
    def destroy(cls, token: str) -> None:
        _partials.pop(token, None)


# ---------------------------------------------------------------------------
# KirakAssociation -- stub (OpenID associations; not used by OAuth2 backends)
# ---------------------------------------------------------------------------

class KirakAssociation(AssociationMixin):
    server_url: str = ""
    handle: str = ""
    secret: bytes = b""
    issued: int = 0
    lifetime: int = 0
    assoc_type: str = ""

    def save(self) -> None:
        pass

    @classmethod
    def store(cls, server_url: str, association: Any) -> None:
        pass

    @classmethod
    def get(cls, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    @classmethod
    def remove(cls, ids_to_delete: Any) -> None:
        pass


# ---------------------------------------------------------------------------
# KirakStorage -- wires everything together
# ---------------------------------------------------------------------------

class KirakStorage(BaseStorage):
    user = KirakSocialUser
    nonce = KirakNonce
    association = KirakAssociation
    code = KirakCode
    partial = KirakPartial

    @classmethod
    def is_integrity_error(cls, exception: Exception) -> bool:
        err_str = str(type(exception).__name__).lower()
        err_msg = str(exception).lower()
        return "integrity" in err_str or "duplicate" in err_msg or "unique" in err_msg
