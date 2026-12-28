# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Send SMS operation - delegates to notifications module provider system."""

from typing import Dict, Any, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNEXPECTED, provider_error

from ._preferences import enforce_preferences


async def _send_sms(
    notifications,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Send SMS using configured SMS provider.

    Raises KirakException on any failure. Returns
    create_success_response(data=<provider result>) on success.
    """
    if not params:
        raise KirakException("SMS parameters are required", code="MISSING_PARAMS", status_code=400)

    message: str = params.get('message', '')

    # Template mode
    template_name = params.get('template_name', '').strip()
    if template_name:
        from ..utils.template_loader import load_template
        from kirak.core.asset_resolver import resolve_asset

        _manifest = getattr(getattr(notifications, "kirak", None), "manifest", None)
        _assets_path = getattr(_manifest, "assets_path", None)
        try:
            template_path = resolve_asset(
                "notifications", "templates", "sms", f"{template_name}.py",
                assets_path=_assets_path,
            )
        except FileNotFoundError as e:
            raise KirakException(str(e), code="TEMPLATE_NOT_FOUND", status_code=404)
        except ValueError as e:  # a name that leaves the templates directory
            raise KirakException(str(e), code="INVALID_TEMPLATE_NAME", status_code=400) from e
        try:
            template_func = load_template(template_path)
        except ValueError as e:
            raise KirakException(str(e), code="TEMPLATE_LOAD_ERROR", status_code=500)

        # Default from kirak.json project_name; a value the caller passes wins.
        template_params = dict(params.get('template_params') or {})
        if not template_params.get('app_name') and _manifest is not None:
            template_params['app_name'] = _manifest.project_name
        try:
            template_content = template_func(template_params)
        except ValueError as ve:
            raise KirakException(str(ve), code="TEMPLATE_PARAMS_ERROR", status_code=400)
        message = template_content.get('message', message)

    if not message:
        raise KirakException(
            "SMS message is required (provide 'message' directly or via template_name)",
            code="MISSING_MESSAGE", status_code=400,
        )

    await enforce_preferences(notifications, params, "sms")

    try:
        provider = notifications._get_sms_provider(params.get('provider'))
        provider_result = await provider.send(
            phone_number=params.get('to', ''),
            message=message,
        )
        if not provider_result.get("success", True):
            raise KirakException(
                provider_result.get("error", "SMS send failed"),
                code="PROVIDER_SEND_FAILED",
                status_code=500,
            )
        provider_result.pop("success", None)
        return create_success_response(data=provider_result)
    except ImportError as e:
        notifications.logger.error(f"SMS provider not available: {str(e)}")
        raise KirakException(str(e), code="PROVIDER_NOT_AVAILABLE", status_code=500)
    except KirakException:
        raise
    except Exception as e:
        notifications.logger.error(f"Error sending SMS: {str(e)}", exc_info=True)
        raise provider_error("SMS_ERROR", KIND_UNEXPECTED) from e