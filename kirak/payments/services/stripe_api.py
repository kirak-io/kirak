# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe's REST API over kirak.core.http, in place of the stripe SDK.

Stripe's API is regular: every call the payments module makes is CRUD on one resource, so this is
three verbs and a path rather than a method per operation. Errors are left to http.classify, whose
rules already match Stripe's (its error body is {"error": {"message": ...}}, which _body_reason
reads), so callers see GatewayError / GatewayUnavailable like every other REST provider.

Why not the SDK: on Cloudflare's free tier importing it costs about 2,500 ms of CPU and the request
is killed before it runs.
"""
import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlencode

from kirak.core import http
from kirak.core.http import GatewayError

from ..utils.constants import GATEWAY_RETRY

STRIPE_CODE = "STRIPE"
HOST = "api.stripe.com"
BASE_URL = f"https://{HOST}/v1"

# The 13 resources the payments module uses, named rather than spelled out at each call site.
# "account" is the account the key belongs to; "accounts" is the connected ones. They are
# different endpoints, and a GET of the plural one lists rather than retrieves.
ACCOUNT_PATH = "account"
ACCOUNTS_PATH = "accounts"
ACCOUNT_LINKS_PATH = "account_links"
BALANCE_PATH = "balance"
BILLING_PORTAL_SESSIONS_PATH = "billing_portal/sessions"
CHECKOUT_SESSIONS_PATH = "checkout/sessions"
CUSTOMERS_PATH = "customers"
DISPUTES_PATH = "disputes"
PAYMENT_INTENTS_PATH = "payment_intents"
PAYMENT_METHODS_PATH = "payment_methods"
PRICES_PATH = "prices"
PRODUCTS_PATH = "products"
REFUNDS_PATH = "refunds"
SETUP_INTENTS_PATH = "setup_intents"
SUBSCRIPTIONS_PATH = "subscriptions"
# The version Kirak speaks, pinned here rather than left to whichever SDK release is installed: a
# silent bump would change how Stripe answers every call.
API_VERSION = "2025-03-31.basil"
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
# Stripe's own default: how far a webhook's timestamp may be from now before it is a replay.
WEBHOOK_TOLERANCE_SECONDS = 300
SIGNATURE_SCHEME = "v1"


class SignatureError(ValueError):
    """A webhook signature that does not match. Separate from a malformed payload because Stripe
    Connect verifies with one secret and then the other, so a mismatch is control flow there."""


def form_pairs(params: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's form encoding: nested dicts and lists become bracket keys
    (line_items[0][price_data][product_data][name]), booleans become true/false, and None is left
    out, which is what the SDK does with a parameter the caller did not set."""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else key
        if value is None:
            continue
        if isinstance(value, dict):
            pairs += form_pairs(value, name)
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    pairs += form_pairs(item, f"{name}[{index}]")
                elif item is not None:
                    pairs.append((f"{name}[{index}]", _scalar(item)))
        else:
            pairs.append((name, _scalar(value)))
    return pairs


def _scalar(value: Any) -> str:
    # bool before the general case: it is an int subclass and Stripe wants true/false, not True/1.
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def verify_webhook(payload: bytes, header: str, secret: str, *,
                   tolerance: int = WEBHOOK_TOLERANCE_SECONDS) -> dict[str, Any]:
    """The event in a signed webhook, or SignatureError.

    Stripe-Signature is t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<payload>">, and may carry
    several v1 values while a secret is being rotated, so any one matching is enough. A payload
    that passes the signature but is not JSON is a ValueError, not a SignatureError: the sender was
    genuine, so there is nothing to retry with another secret."""
    if not secret:
        raise SignatureError("no webhook secret")
    timestamp, signatures = _parse_signature(header)
    if abs(time.time() - timestamp) > tolerance:
        raise SignatureError("the signature timestamp is outside the tolerance window")
    expected = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + payload,
                        hashlib.sha256).hexdigest().encode("utf-8")
    # Compared as bytes: compare_digest rejects a non-ASCII str with TypeError.
    if not any(hmac.compare_digest(expected, candidate.encode("utf-8")) for candidate in signatures):
        raise SignatureError("no signature matched")
    return json.loads(payload)


def _parse_signature(header: str) -> tuple[int, list[str]]:
    """(timestamp, v1 signatures) of a Stripe-Signature header."""
    timestamp: Optional[int] = None
    signatures: list[str] = []
    for part in (header or "").split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            try:
                timestamp = int(value)
            except ValueError:
                raise SignatureError("the signature timestamp is not a number") from None
        elif name == SIGNATURE_SCHEME and value:
            signatures.append(value)
    if timestamp is None or not signatures:
        raise SignatureError("the signature header has no timestamp or no v1 signature")
    return timestamp, signatures


class StripeApi:
    """One Stripe account's API, for one provider instance.

    The key and the timeout belong to the instance, not to the process: the SDK kept both in module
    globals, so two stripe instances with different accounts overwrote each other's settings.
    """

    def __init__(self, api_key: str, *, timeout: float, logger: Optional[logging.Logger] = None,
                 label: str = "[STRIPE]", base_url: str = BASE_URL) -> None:
        self._api_key = api_key
        self._timeout = timeout
        self._label = label
        self.logger = logger or logging.getLogger(__name__)
        self._http = http.client(timeout=timeout, allowed_hosts=[HOST], base_url=base_url)

    async def get(self, path: str, params: Optional[dict[str, Any]] = None, *,
                  account: Optional[str] = None) -> Any:
        return await self._request("GET", path, params, account=account)

    async def post(self, path: str, params: Optional[dict[str, Any]] = None, *,
                   account: Optional[str] = None, idempotency_key: Optional[str] = None) -> Any:
        return await self._request("POST", path, params, account=account,
                                   idempotency_key=idempotency_key)

    async def delete(self, path: str, *, account: Optional[str] = None) -> Any:
        return await self._request("DELETE", path, None, account=account)

    async def _request(self, method: str, path: str, params: Optional[dict[str, Any]], *,
                       account: Optional[str] = None, idempotency_key: Optional[str] = None) -> Any:
        headers = {"Authorization": f"Bearer {self._api_key}", "Stripe-Version": API_VERSION}
        if account:
            # Connect: the call is made on the merchant's account, not the platform's.
            headers["Stripe-Account"] = account
        options: dict[str, Any] = {}
        if method == "POST":
            headers["Content-Type"] = FORM_CONTENT_TYPE
            # Always, as the SDK does: a POST that times out may have been processed, so a retry
            # without a key would charge twice. With one, Stripe returns the first result instead,
            # which is what makes the retry below safe.
            headers["Idempotency-Key"] = idempotency_key or str(uuid.uuid4())
            # Encoded here rather than passed as data=: httpx reads a list of pairs as a streaming
            # body, and a dict would lose the repeated keys Stripe allows (expand[]).
            options["content"] = urlencode(form_pairs(params or {}))
            options["retry"] = True
        elif params:
            # A list of pairs, for the same reason, and bracket keys work in a query string too.
            options["params"] = form_pairs(params)
        try:
            return await http.request_json(self._http, method, path, error_code=STRIPE_CODE,
                                           timeout=self._timeout, headers=headers, **GATEWAY_RETRY,
                                           **options)
        except GatewayError as error:
            # PaymentProvider._gateway_error logged every failed call while the providers caught
            # the SDK's exceptions themselves. They no longer catch anything, so this is the one
            # place that still sees them all.
            self.logger.error(f"{self._label} {error.code} ({error.kind}): {error}")
            raise
