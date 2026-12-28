# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Conversation history, owned by the caller who started it. Redis first, database fallback.

A conversation belongs to the signed-in user who started it, or to nobody when a guest started
it. A user's conversation is loaded only for that user; a guest conversation for whoever holds
its id, which Kirak generates (a random UUID), so the id works like a session cookie. Anyone else
gets CONVERSATION_NOT_FOUND, as if it did not exist.

The ai_conversations row rules (kirak/ai/ai_models.json) give a caller only their own rows. A rule
cannot say "holds the id", so guest conversations are open to system alone: a conversation is loaded
as system by its exact id and its owner checked here, as for the Redis value, which carries it.
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple
from uuid import uuid4

from kirak.core.access_levels import GUEST_ROLE
from kirak.core.context import as_system, user_context
from kirak.core.exceptions import KirakException
from kirak.core.utils.redis_keys import redis_key

CONVERSATION_TTL_SECONDS = 3600
CONVERSATIONS_MODEL = "ai_conversations"


def owner_of(current_user: Any) -> Optional[Any]:
    """The user a conversation started by this caller belongs to; None for a guest."""
    if not isinstance(current_user, dict) or current_user.get("role", GUEST_ROLE) == GUEST_ROLE:
        return None
    return current_user.get("user_id") or current_user.get("id")


def may_continue(owner: Any, current_user: Any) -> bool:
    return owner is None or str(owner) == str(owner_of(current_user))


def conversation_not_found() -> KirakException:
    return KirakException(
        "No conversation with this id, or it has expired. Start one with new_conversation: true.",
        code="CONVERSATION_NOT_FOUND", status_code=404,
    )


class ConversationStore:
    """Loads and saves one caller's conversations."""

    def __init__(self, current_user: Any, redis=None, ai_module=None):
        self._caller = current_user if isinstance(current_user, dict) else {}
        self._redis = redis
        self._ai = ai_module
        self._owner: Dict[str, Any] = {}  # conversation_id -> owner, for the ones that exist

    @property
    def _kirak(self):
        return getattr(self._ai, "_kirak_instance", None)

    async def load(self, conversation_id: str):
        """The history, or None when the conversation does not exist for this caller."""
        if self._redis is not None:
            return await self._load_redis(conversation_id)
        if self._kirak is not None:
            return await self._load_db(conversation_id)
        return None

    async def save(self, conversation_id: str, messages: list, ttl: int) -> None:
        if self._redis is not None:
            await self._save_redis(conversation_id, messages, ttl)
        elif self._kirak is not None:
            await self._save_db(conversation_id, messages, ttl)

    # ------------------------------------------------------------------
    # Redis
    # ------------------------------------------------------------------

    async def _load_redis(self, conversation_id: str):
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        raw = await self._redis.get(redis_key("ai", "conv", conversation_id))
        if raw is None:
            return None
        value = json.loads(raw)
        if not may_continue(value.get("owner"), self._caller):
            return None
        self._owner[conversation_id] = value.get("owner")
        return ModelMessagesTypeAdapter.validate_json(value["messages"])

    async def _save_redis(self, conversation_id: str, messages: list, ttl: int) -> None:
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        owner = self._owner.get(conversation_id, owner_of(self._caller))
        value = {"owner": owner, "messages": ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8")}
        await self._redis.set(redis_key("ai", "conv", conversation_id), json.dumps(value), ex=ttl)

    # ------------------------------------------------------------------
    # Database
    # ------------------------------------------------------------------

    async def _load_db(self, conversation_id: str):
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        with as_system():
            result = await self._kirak.fetch(CONVERSATIONS_MODEL, {"conversation_id": conversation_id}, limit=1)
        rows = result.get("data") or []
        if not rows or not may_continue(rows[0].get("user_id"), self._caller):
            return None
        row = rows[0]
        expires_at = row.get("expires_at")
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if expires_at is not None:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > expires_at:
                return None
        self._owner[conversation_id] = row.get("user_id")
        raw = row.get("messages", "")
        return ModelMessagesTypeAdapter.validate_json(raw.encode() if isinstance(raw, str) else raw)

    async def _save_db(self, conversation_id: str, messages: list, ttl: int) -> None:
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        data = {
            "messages": ModelMessagesTypeAdapter.dump_json(messages).decode("utf-8"),
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat(),
        }
        owner = self._owner.get(conversation_id, owner_of(self._caller))
        with as_system() if owner is None else user_context(self._caller):
            if conversation_id in self._owner:
                await self._kirak.update(CONVERSATIONS_MODEL, {"conversation_id": conversation_id}, data)
            else:
                # The create rule fills in the caller's user_id; a guest's row, made as system, has none.
                await self._kirak.create(CONVERSATIONS_MODEL, {"conversation_id": conversation_id, **data})


async def open_conversation(ai, enabled: bool, params: Dict[str, Any], current_user: Any,
                            redis=None) -> Tuple[Optional[str], Optional[ConversationStore], Optional[list]]:
    """(conversation_id, store, history) for a run; (None, None, None) without a conversation.

    new_conversation starts one with a Kirak-generated id. A conversation_id must name an existing
    conversation this caller may continue. A resumed run (after an approval) carries the id and
    whether it was new, under the private keys _conversation_id / _conversation_new.
    """
    if "_conversation_id" in params:
        conversation_id, new = params["_conversation_id"], bool(params.get("_conversation_new"))
    elif params.get("new_conversation"):
        conversation_id, new = str(uuid4()), True
    else:
        conversation_id, new = params.get("conversation_id"), False
    if not conversation_id or not enabled:
        return None, None, None

    has_db = getattr(getattr(ai, "_kirak_instance", None), "db", None) is not None
    if redis is None and not has_db:
        raise KirakException(
            "conversation_id requires Redis or a database. Set KIRAK_REDIS_URL or ensure a database is configured.",
            code="STORAGE_UNAVAILABLE", status_code=503,
        )
    store = ConversationStore(current_user, redis=redis, ai_module=ai)
    if new:
        return conversation_id, store, None
    history = await store.load(str(conversation_id))
    if history is None:
        raise conversation_not_found()
    return str(conversation_id), store, history
