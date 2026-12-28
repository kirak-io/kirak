# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Provider webhooks. The signature is the authentication, so the route takes no user token. A delivery is checked
against the profile's signature scheme, recorded once per (integration, delivery id), and matched to the connection
its account belongs to. The app's handlers then run before the answer, up to a time budget:

    handlers done in time  -> 200, or 500 when one failed (the provider sends the event again)
    still running          -> 200; the run finishes in the background
    worker lost mid-run    -> the event's lease expires; retry_webhook_events() runs it again

A failed event is also retried by retry_webhook_events(), after a growing wait, up to MAX_ATTEMPTS runs (a provider
that does not resend, such as GitHub). Handlers can therefore run more than once for an event: they must be
idempotent."""
import asyncio
import hashlib
import json
from urllib.parse import parse_qsl
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from kirak.core import webhooks as core_webhooks
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException, ValidationError
from kirak.monitoring.audit import emit_audit_event

from .. import store
from ..instances import instance
from ..tokens import dotted, utc_now
from .connections import describe

EVENTS_MODEL = "integration_webhook_events"
PUBLIC_KEY_SETTING = "public_key"
DEFAULT_RETENTION_DAYS = 7
NOT_SUPPORTED = "INTEGRATION_WEBHOOKS_NOT_SUPPORTED"
HANDLER_FAILED = "INTEGRATION_WEBHOOK_HANDLER_FAILED"
# Inside the shortest provider timeouts (Slack and Zoom wait about 3 seconds), leaving room for the network.
HANDLER_BUDGET_SECONDS = 2.0
# A run that holds an event longer is taken as lost (its worker stopped), and the event is run again.
LEASE_SECONDS = 300
MAX_ATTEMPTS = 5
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
SWEEP_LIMIT = 100
EPOCH = datetime(1970, 1, 1)

PROCESSING, PROCESSED, FAILED, SKIPPED = "processing", "processed", "failed", "skipped"


FORM = "form"


def _payload(config: Dict[str, Any], body: bytes) -> Any:
    """The delivery's payload: the JSON body, or a form-encoded body's fields by name (webhooks.format form,
    Twilio). ValueError when the body is not what the profile says."""
    if config.get("format") == FORM:
        return dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    return json.loads(body)


def webhook_config(provider: Any) -> Dict[str, Any]:
    config = provider.effective.get("webhooks")
    if not config:
        raise KirakException(f"integration {provider.name}: its profile declares no webhooks",
                             code=NOT_SUPPORTED, status_code=404)
    return config


def _secret(provider: Any, config: Dict[str, Any]) -> str:
    field = config.get("secret") or "webhook_secret"
    value = getattr(provider, field, None)
    if not value:
        raise ConfigurationError(f"KIRAK_INTEGRATION_{provider.name.upper()}_{field.upper()} is not set; "
                                 "it checks this integration's webhook signatures", config_key=field)
    return value


def _verification_key(provider: Any, config: Dict[str, Any]) -> str:
    """What checks the signature: the webhook secret, or for a public_key signature the instance's public key (a
    setting, since a public key is not secret)."""
    if config["signature"].get("kind") != core_webhooks.KIND_PUBLIC_KEY:
        return _secret(provider, config)
    public_key = provider.setting_values().get(PUBLIC_KEY_SETTING)
    if not public_key:
        raise ConfigurationError(f"settings.{PUBLIC_KEY_SETTING} is not set; it checks this integration's webhook "
                                 "signatures", config_key=PUBLIC_KEY_SETTING)
    return public_key


def event_name(config: Dict[str, Any], headers: Dict[str, str], data: Any) -> str:
    """The event's name: the event header or a field of the body, with the body's action field after a dot when
    the profile names one."""
    spec = config.get("event") or {}
    if spec.get("path"):
        found = dotted(data, spec["path"])
        name = found if isinstance(found, str) else ""
    else:
        name = headers.get(str(spec.get("header", "")).lower()) or ""
    action = dotted(data, spec.get("action_path")) if spec.get("action_path") else None
    return f"{name}.{action}" if action else name


def delivery_id(config: Dict[str, Any], headers: Dict[str, str], body: bytes, data: Any = None) -> str:
    """The delivery's id: a header, or a field of the body; else the body's hash, so a repeat is still caught."""
    spec = config.get("delivery_id") or {}
    if spec.get("path"):
        found = dotted(data, spec["path"])
        value = str(found) if isinstance(found, (str, int)) and not isinstance(found, bool) else None
    else:
        value = headers.get(spec["header"].lower()) if spec.get("header") else None
    return value or hashlib.sha256(body).hexdigest()


def _account_of(config: Dict[str, Any], data: Any) -> Optional[str]:
    value = dotted(data, config.get("account_path")) if config.get("account_path") else None
    return None if value is None else str(value)


def _handler_view(row: Dict[str, Any]) -> Dict[str, Any]:
    return {**describe(row), "account_id": row.get("account_id")}


async def _connection_for(module: Any, name: str, account: Optional[str]) -> Optional[Dict[str, Any]]:
    if account is None:
        return None
    rows = await store.find(module._kirak, {"integration": name})
    match = next((row for row in rows if row.get("account_id") == account), None)
    return None if match is None else _handler_view(match)


async def _connection_by_id(module: Any, connection_id: Any) -> Optional[Dict[str, Any]]:
    if connection_id is None:
        return None
    rows = await store.find(module._kirak, {"id": connection_id})
    return _handler_view(rows[0]) if rows else None


def _retry_at(attempts: int) -> datetime:
    """When a failed event may run again: a minute after the first failure, doubling, at most an hour."""
    wait = min(RETRY_BASE_SECONDS * 2 ** max(attempts - 1, 0), RETRY_MAX_SECONDS)
    return utc_now() + timedelta(seconds=wait)


async def _update_events(module: Any, where: Dict[str, Any], data: Dict[str, Any]) -> int:
    with as_system():
        result = await module._kirak.update(EVENTS_MODEL, where, data)
    return int((result.get("data") or {}).get("updated_count") or 0)


async def _fetch_events(module: Any, filters: Dict[str, Any], limit: int) -> list:
    with as_system():
        rows = (await module._kirak.fetch(EVENTS_MODEL, filters, limit=limit)).get("data") or []
    for row in rows:
        for field in ("lease_until", "received_at"):
            if isinstance(row.get(field), str):
                row[field] = datetime.fromisoformat(row[field]).replace(tzinfo=None)
    return rows


async def _record(module: Any, name: str, delivery: str, event: str, data: Any,
                  connection: Optional[Dict[str, Any]], has_handlers: bool) -> Optional[Any]:
    """Insert the event row, holding its lease when there are handlers to run. The unique key (integration,
    delivery id) refuses a repeat: None for a duplicate."""
    values = {
        "integration": name,
        "delivery_id": delivery,
        "event": event,
        "connection_id": connection["id"] if connection else None,
        "status": PROCESSING if has_handlers else SKIPPED,
        "lease_until": utc_now() + timedelta(seconds=LEASE_SECONDS) if has_handlers else EPOCH,
        "attempts": 0,
        "payload": data,
        "received_at": utc_now(),
    }
    try:
        with as_system():
            result = await module._kirak.create(EVENTS_MODEL, values)
    except ValidationError:
        return None
    return store.created_id(result)


async def _handle_webhook(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    name = payload["integration"]
    provider = instance(module, name)
    config = webhook_config(provider)
    body = payload["body"].encode("utf-8")
    headers = {key.lower(): value for key, value in payload["headers"].items()}
    key = _verification_key(provider, config)
    try:
        core_webhooks.verify_signature(core_webhooks.scheme_from_config(config["signature"]),
                                       secret=key, headers=headers, body=body,
                                       method=payload["method"], url=payload["url"])
    except core_webhooks.WebhookRejected as rejected:
        module.logger.warning("integration %s: webhook rejected (%s)", name, rejected.reason)
        emit_audit_event("integrations.webhook_rejected", metadata={"integration": name, "reason": rejected.reason})
        raise
    try:
        data = _payload(config, body)
    except ValueError as exc:
        raise KirakException("The webhook body is not JSON", code="INTEGRATION_WEBHOOK_BODY_INVALID",
                             status_code=400) from exc
    answer = core_webhooks.answer_signed_handshake(config.get("handshake") or {}, secret=key, data=data)
    if answer is not None:
        return create_success_response(data={"handshake": answer})
    event = event_name(config, headers, data)
    connection = await _connection_for(module, name, _account_of(config, data))
    has_handlers = bool(module.webhook_handlers_for(name, event))
    delivery = delivery_id(config, headers, body, data)
    row_id = await _record(module, name, delivery, event, data, connection, has_handlers)
    duplicate = row_id is None
    if duplicate:
        # The provider sends an event again after a failure or a timeout: run it again unless it was handled or a
        # run still holds it.
        row_id = await _claim_redelivery(module, name, delivery) if has_handlers else None
        if row_id is None:
            return create_success_response(data={"duplicate": True, "integration": name, "event": event})
    outcome = SKIPPED
    if has_handlers:
        outcome = await module.run_webhook_handlers(name, event, data, connection, row_id, HANDLER_BUDGET_SECONDS)
    if outcome == FAILED:
        raise KirakException("A webhook handler failed; the provider may send the event again",
                             code=HANDLER_FAILED, status_code=500, details={"event_id": row_id})
    return create_success_response(data={"duplicate": False, "event_id": row_id, "integration": name,
                                         "event": event, "status": outcome or PROCESSING, "redelivery": duplicate})


async def _claim(module: Any, where: Dict[str, Any]) -> bool:
    """Take an event's lease with one conditional update: of two workers, only one changes the row."""
    return await _update_events(module, where, {
        "status": PROCESSING, "lease_until": utc_now() + timedelta(seconds=LEASE_SECONDS)}) == 1


async def _claim_redelivery(module: Any, name: str, delivery: str) -> Optional[Any]:
    """The event's id when a resent delivery may run it: it failed (any wait before the next retry is skipped,
    since the provider asked), or the run that held it was lost."""
    rows = await _fetch_events(module, {"integration": name, "delivery_id": delivery}, 1)
    if not rows:
        return None
    row = rows[0]
    if row["status"] == FAILED and await _claim(module, {"id": row["id"], "status": FAILED}):
        return row["id"]
    if row["status"] == PROCESSING and await _claim(module, {"id": row["id"], "status": PROCESSING,
                                                             "lease_until__lt": utc_now()}):
        return row["id"]
    return None


async def run_handlers(module: Any, name: str, event: str, data: Any, connection: Optional[Dict[str, Any]],
                       row_id: Any) -> str:
    """Run every handler registered for the event, then store the outcome on the event row and return it. A
    handler that raises marks the row failed with the exception's type (the message is not stored: it may carry the
    body), and sets when it may be retried."""
    status, error = PROCESSED, None
    for handler in module.webhook_handlers_for(name, event):
        try:
            await handler({"event": event, "payload": data}, connection)
        except Exception as exc:
            status, error = FAILED, type(exc).__name__
            module.logger.error("integration %s: webhook handler for %s failed (%s)", name, event, error)
    rows = await _fetch_events(module, {"id": row_id}, 1)
    attempts = int(rows[0].get("attempts") or 0) + 1 if rows else 1
    await _update_events(module, {"id": row_id}, {
        "status": status, "attempts": attempts, "last_error": error,
        "lease_until": _retry_at(attempts) if status == FAILED else EPOCH})
    return status


async def run_within(task: "asyncio.Future[str]", budget: float) -> Optional[str]:
    """The handlers' outcome when they finish within the budget, else None; the task keeps running."""
    done, _ = await asyncio.wait({task}, timeout=budget)
    return task.result() if done else None


async def retry_events(module: Any, limit: int = SWEEP_LIMIT) -> int:
    """Run again the events whose run was lost or that failed and are due, up to MAX_ATTEMPTS runs each; returns how
    many ran. Every worker may sweep: the lease decides who runs an event."""
    now = utc_now()
    rows = await _fetch_events(module, {"status__in": [PROCESSING, FAILED], "lease_until__lt": now,
                                        "attempts__lt": MAX_ATTEMPTS}, limit)
    ran = 0
    for row in rows:
        if not module.webhook_handlers_for(row["integration"], row["event"] or ""):
            await _update_events(module, {"id": row["id"], "status": row["status"]},
                                 {"status": SKIPPED, "lease_until": EPOCH})
            continue
        if not await _claim(module, {"id": row["id"], "status": row["status"], "lease_until__lt": now}):
            continue
        connection = await _connection_by_id(module, row.get("connection_id"))
        await run_handlers(module, row["integration"], row["event"] or "", row.get("payload"), connection, row["id"])
        ran += 1
    return ran


async def forget_user_events(module: Any, user_id: Any) -> None:
    """Delete the event rows of a user's connections: their payloads may hold the user's data."""
    ids = [row["id"] for row in await store.find(module._kirak, {"user_id": user_id})]
    if not ids:
        return
    with as_system():
        await module._kirak.destroy(EVENTS_MODEL, {"connection_id__in": ids})


async def prune_events(module: Any, days: int = DEFAULT_RETENTION_DAYS) -> int:
    """Delete the event rows older than the retention (the payloads go with them). Call it from a scheduled job."""
    cutoff = utc_now() - timedelta(days=days)
    with as_system():
        result = await module._kirak.destroy(EVENTS_MODEL, {"received_at__lt": cutoff})
    return int((result.get("data") or {}).get("deleted_count") or 0)
