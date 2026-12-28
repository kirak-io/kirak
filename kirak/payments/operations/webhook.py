# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""webhook operation: verify and process a gateway webhook, then name the event."""

from typing import Any, Dict, Optional

from kirak.core.context import SYSTEM_USER, set_user_context
from kirak.core.exceptions import KirakException

from ..providers.base import AMOUNT_MISMATCH_EVENT_TYPE, PAYMENT_AMOUNT_MISMATCH_EVENT
from ..utils.validators import validate_webhook_params

HOOK_PREFIX = "after_"


def neutral_event(mapped: Optional[str]) -> Optional[str]:
    """The provider-neutral event name for an EVENT_MAP value.

    EVENT_MAP values may still be written as hook names ("after_payment_completed"); the
    event name a hook sees is the same without the prefix ("payment_completed").
    """
    if not mapped:
        return None
    return mapped[len(HOOK_PREFIX):] if mapped.startswith(HOOK_PREFIX) else mapped


async def _webhook(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Webhook parameters are required", code="MISSING_PARAMS", status_code=400)

    service_name = params.get("service") or params.get("provider")
    if not service_name:
        raise KirakException("provider is required for webhooks", code="MISSING_SERVICE", status_code=400)

    validation = await validate_webhook_params(params, payments._logger)
    if not validation["success"]:
        raise KirakException(
            validation["error"],
            code=validation.get("code", "INVALID_WEBHOOK_PARAMS"),
            status_code=validation.get("status_code", 400),
        )

    try:
        provider = payments._get_provider(service_name)
        result = await provider.handle_webhook(params)
    except KirakException:
        raise
    except (ImportError, ValueError) as e:
        payments._logger.error(f"Provider error: {e}")
        raise KirakException(str(e), code="PROVIDER_ERROR", status_code=400)
    except Exception as e:
        payments._logger.error(f"Error handling webhook: {e}", exc_info=True)
        raise KirakException(str(e), code="WEBHOOK_ERROR", status_code=500)

    # result is create_success_response(data={"event_type": ..., ...}). The .get("data", result)
    # guards against a third-party provider that still returns a flat (unenveloped) dict.
    event_data = result.get("data", result)
    if event_data.get("dispute_status") is not None:
        # Kirak's dispute status on every provider; the gateway's kept next to it
        event_data["gateway_dispute_status"] = event_data["dispute_status"]
        event_data["dispute_status"] = provider._dispute_status(event_data["dispute_status"])
    if event_data.get("already_processed"):
        # A repeat must not run the user's fulfilment again, so it carries no event name.
        payments._logger.info(f"[WEBHOOK] {event_data.get('event_type')} was already processed")
        event_data["event"] = None
    elif event_data.get("event_type") == AMOUNT_MISMATCH_EVENT_TYPE:
        event_data["event"] = PAYMENT_AMOUNT_MISMATCH_EVENT
    else:
        event_data["event"] = neutral_event(provider.EVENT_MAP.get(event_data.get("event_type", "")))
    # The one deliberate unscoped system in Kirak: the gateway signature was verified above, so
    # the rest of this gateway request (the after_webhook hooks and whatever they call) runs as
    # system. No user is involved, and it cannot be scoped: dispatch runs the after hooks after
    # this returns. Before verification (before_webhook) the request runs as guest.
    set_user_context(dict(SYSTEM_USER))
    return result
