# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Send webhook operation - delegates to notifications module provider system."""

from typing import Dict, Any, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNEXPECTED, provider_error

from ._preferences import enforce_preferences


async def _send_webhook(
    notifications,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Deliver an event to a webhook using the configured webhook provider.

    Raises KirakException on any failure. Returns
    create_success_response(data=<provider result>) on success.
    """
    if not params:
        raise KirakException("Webhook parameters are required", code="MISSING_PARAMS", status_code=400)

    event = params.get('event')
    if not event:
        raise KirakException("Webhook 'event' is required", code="MISSING_EVENT", status_code=400)

    await enforce_preferences(notifications, params, "webhook")

    try:
        provider = notifications._get_webhook_provider(params.get('provider'))
        provider_result = await provider.send(to=params.get('to'), event=event, data=params.get('data') or {})
        if not provider_result.get("success", True):
            raise KirakException(
                provider_result.get("error", "Webhook send failed"),
                code="PROVIDER_SEND_FAILED",
                status_code=500,
            )
        provider_result.pop("success", None)
        return create_success_response(data=provider_result)
    except ImportError as e:
        notifications.logger.error(f"Webhook provider not available: {str(e)}")
        raise KirakException(str(e), code="PROVIDER_NOT_AVAILABLE", status_code=500)
    except KirakException:
        raise
    except Exception as e:
        notifications.logger.error(f"Error sending webhook: {str(e)}", exc_info=True)
        raise provider_error("WEBHOOK_ERROR", KIND_UNEXPECTED) from e
