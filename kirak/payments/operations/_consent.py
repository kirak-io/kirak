# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The customer's consent to future charges, recorded when a payment method is saved."""

from datetime import datetime, timezone
from typing import Any, Dict

from kirak.core.context import get_request_context
from kirak.core.exceptions import KirakException


def consent_from_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Validate params["consent"] and add where it was given (ip, user agent).

    Card networks and EU/UK rules require proof the customer agreed to be charged
    later, so a method is never saved without the version of the text they agreed to.
    """
    consent = params.get("consent")
    if not isinstance(consent, dict) or not consent.get("text_version"):
        raise KirakException(
            "consent.text_version is required to save a payment method",
            code="CONSENT_REQUIRED", status_code=400,
        )
    # agreed_at is evidence of when the customer agreed, so it is always stamped here,
    # server-side -- a caller-supplied value is ignored, never trusted.
    recorded: Dict[str, Any] = {
        "text_version": str(consent["text_version"]),
        "agreed_at": datetime.now(timezone.utc).isoformat(),
    }
    request = get_request_context()
    if request is None:
        return recorded
    client = getattr(request, "client", None)
    if client is not None and getattr(client, "host", None):
        recorded["ip"] = client.host
    user_agent = request.headers.get("user-agent")
    if user_agent:
        recorded["user_agent"] = user_agent
    return recorded
