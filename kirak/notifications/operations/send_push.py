# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Send push notification operation - delegates to notifications module provider system."""

from typing import Dict, Any, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNEXPECTED, provider_error

from ._preferences import enforce_preferences


async def _send_push(
    notifications,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Send push notification using configured push provider.

    Raises KirakException on any failure. Returns
    create_success_response(data=<provider result>) on success.
    """
    if not params:
        raise KirakException("Push notification parameters are required", code="MISSING_PARAMS", status_code=400)

    to = params.get('to') or []
    tokens = to if isinstance(to, list) else [to]
    if not tokens:
        raise KirakException("At least one device token (to) is required", code="MISSING_TO", status_code=400)

    await enforce_preferences(notifications, params, "push")

    try:
        provider = notifications._get_push_provider(params.get('provider'))
        provider_result = await provider.send(
            tokens=tokens,
            title=params.get('title', ''),
            body=params.get('body', ''),
            data=params.get('data'),
        )
        if not provider_result.get("success", True):
            raise KirakException(
                provider_result.get("error", "Push send failed"),
                code="PROVIDER_SEND_FAILED",
                status_code=500,
            )
        provider_result.pop("success", None)
        return create_success_response(data=provider_result)
    except ImportError as e:
        notifications.logger.error(f"Push provider not available: {str(e)}")
        raise KirakException(str(e), code="PROVIDER_NOT_AVAILABLE", status_code=500)
    except KirakException:
        raise
    except Exception as e:
        notifications.logger.error(f"Error sending push notification: {str(e)}", exc_info=True)
        raise provider_error("PUSH_ERROR", KIND_UNEXPECTED) from e
