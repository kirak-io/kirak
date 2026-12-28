# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Send chat message operation - delegates to notifications module provider system."""

from typing import Dict, Any, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNEXPECTED, provider_error

from ._preferences import enforce_preferences


async def _send_im(
    notifications,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Send a chat / workspace message using the configured im provider.

    Raises KirakException on any failure. Returns
    create_success_response(data=<provider result>) on success.
    """
    if not params:
        raise KirakException("Chat message parameters are required", code="MISSING_PARAMS", status_code=400)

    to = params.get('to')
    text = params.get('text')
    if not to:
        raise KirakException("Chat message 'to' is required", code="MISSING_RECIPIENT", status_code=400)
    if not text:
        raise KirakException("Chat message 'text' is required", code="MISSING_MESSAGE", status_code=400)

    await enforce_preferences(notifications, params, "im")

    try:
        provider = notifications._get_im_provider(params.get('provider'))
        provider_result = await provider.send(to=to, text=text, blocks=params.get('blocks'))
        if not provider_result.get("success", True):
            raise KirakException(
                provider_result.get("error", "Chat message send failed"),
                code="PROVIDER_SEND_FAILED",
                status_code=500,
            )
        provider_result.pop("success", None)
        return create_success_response(data=provider_result)
    except ImportError as e:
        notifications.logger.error(f"Chat provider not available: {str(e)}")
        raise KirakException(str(e), code="PROVIDER_NOT_AVAILABLE", status_code=500)
    except KirakException:
        raise
    except Exception as e:
        notifications.logger.error(f"Error sending chat message: {str(e)}", exc_info=True)
        raise provider_error("IM_ERROR", KIND_UNEXPECTED) from e
