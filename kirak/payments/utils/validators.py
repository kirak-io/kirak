# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Dict, Any
import logging
import re

from kirak.core.exceptions import KirakException

from .currency import exponent


async def validate_payment_params(params: Dict[str, Any], config=None, logger=None) -> Dict[str, Any]:
    """
    Async validator for runtime payment params.
    Required: user_id, amount (int minor units), currency (3 letters), name, type ('one_time'|'subscription')
    """
    if logger:
        # Keys only: the values include the buyer's email and phone.
        logger.debug(f"[VALIDATOR] validate_payment_params keys: {sorted(params) if isinstance(params, dict) else None}")

    if not params or not isinstance(params, dict):
        return {"success": False, "error": "params must be a dict", "status_code": 400}

    required = ["user_id", "amount", "currency", "name", "type"]
    for key in required:
        if key not in params:
            return {"success": False, "error": f"Missing required param: {key}", "status_code": 400}

    # user_id
    if not str(params["user_id"]).strip():
        return {"success": False, "error": "user_id must be provided", "status_code": 400}

    # amount: a JSON integer only -- not a numeric string, a float, or a bool (an int to
    # Python, but never an amount)
    amt = params["amount"]
    if isinstance(amt, bool) or not isinstance(amt, int):
        return {"success": False, "error": "amount must be an integer in minor units", "status_code": 400}
    if amt < 0:
        return {"success": False, "error": "amount must be non-negative integer", "status_code": 400}

    # currency normalize
    cur = str(params["currency"]).strip().upper()
    if not re.match(r"^[A-Z]{3}$", cur):
        return {"success": False, "error": "currency must be a 3-letter code", "status_code": 400}
    try:
        exponent(cur)
    except KirakException as e:
        return {"success": False, "error": e.message, "status_code": e.status_code}
    params["currency"] = cur

    # name
    if not str(params["name"]).strip():
        return {"success": False, "error": "name must be provided", "status_code": 400}

    # quantity
    try:
        qty = int(params.get("quantity", 1))
    except Exception:
        return {"success": False, "error": "quantity must be integer", "status_code": 400}
    if qty < 1:
        return {"success": False, "error": "quantity must be >=1", "status_code": 400}
    params["quantity"] = qty

    # type
    ptype = str(params["type"]).strip()
    if ptype not in ("one_time", "subscription"):
        return {"success": False, "error": "type must be 'one_time' or 'subscription'", "status_code": 400}
    params["type"] = ptype
    # A subscription's plan sets its price, so 0 is allowed there; a one-time payment
    # (and an off-session charge) of nothing is a mistake the gateway would refuse later.
    if ptype == "one_time" and amt == 0:
        return {"success": False, "error": "amount must be at least 1 for a one-time payment", "status_code": 400}

    pm = params.get("payment_meta", {})
    if not isinstance(pm, (dict, list)):
        return {"success": False, "error": "payment_meta must be an object (dict/list)", "status_code": 400}

    return {"success": True}
async def validate_webhook_params(params: Dict[str, Any], logger: logging.Logger) -> Dict[str, Any]:
    """Validate webhook parameters"""
    # Service only: the raw request carries buyer data and the signature header.
    logger.debug(f"[VALIDATE_WEBHOOK] Validating webhook parameters for {(params or {}).get('service')!r}")
    
    if not params:
        logger.error("[VALIDATE_WEBHOOK] No parameters provided")
        return {
            "success": False,
            "error": "Webhook parameters are required",
            "code": "MISSING_PARAMS",
            "status_code": 400
        }

    if 'payload' not in params:
        logger.error("[VALIDATE_WEBHOOK] Missing payload parameter")
        return {
            "success": False,
            "error": "Webhook payload is required",
            "code": "MISSING_PAYLOAD",
            "status_code": 400
        }

    if 'signature' not in params:
        logger.error("[VALIDATE_WEBHOOK] Missing signature parameter")
        return {
            "success": False,
            "error": "Webhook signature is required",
            "code": "MISSING_SIGNATURE",
            "status_code": 400
        }

    return {"success": True}