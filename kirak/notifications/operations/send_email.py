# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Send email operation - delegates to notifications module provider system."""

import os
from email.utils import formataddr, parseaddr
from pathlib import Path
from typing import Dict, Any, Optional, List

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNEXPECTED, provider_error

from ..utils.path_config import get_attachment_path
from ._preferences import enforce_preferences


async def _send_email(
    notifications,
    model_name: str,
    params: Optional[Dict[str, Any]] = None,
    current_user=None
) -> Dict[str, Any]:
    """
    Send email using configured email provider.

    Supports two modes:
    - Direct mode: provide subject + html_body/text_body directly in params
    - Template mode: provide template_name (and optionally template_params) to
      render content from a Python template file

    Checks event_type against the declared event types, and the user's preferences
    when user_id is provided.
    Triggers before_send_email and after_send_email hooks.

    Raises KirakException on any failure. Returns
    create_success_response(data=<provider result>) on success.
    """
    if not params:
        raise KirakException("Email parameters are required", code="MISSING_PARAMS", status_code=400)

    await enforce_preferences(notifications, params, "email")

    to_email = params.get('to', '').strip()
    from_email = (params.get('from_email') or notifications.config.email_from_address or '').strip()

    if not to_email:
        raise KirakException("Recipient email (to) is required", code="MISSING_TO", status_code=400)

    if not from_email:
        raise KirakException(
            "Sender email not configured. Provide 'from_email' in params or set "
            "notifications.email_from_address in kirak.json",
            code="MISSING_FROM_EMAIL", status_code=500,
        )
    # Every provider gets one From value; a sender that already names itself keeps its name.
    from_name = notifications.config.email_from_name
    if from_name and not parseaddr(from_email)[0]:
        from_email = formataddr((from_name, from_email))

    # Start with direct-mode values; template mode will override these if template_name is given
    subject: str = params.get('subject', '')
    html_body: str = params.get('html_body', '')
    text_body: str = params.get('text_body', '')
    attachments: Optional[List[str]] = None

    # Template mode
    template_name = params.get('template_name', '').strip()
    if template_name:
        from ..utils.template_loader import load_template
        from kirak.core.asset_resolver import resolve_asset

        _manifest = getattr(getattr(notifications, "kirak", None), "manifest", None)
        _assets_path = getattr(_manifest, "assets_path", None)
        try:
            template_path = resolve_asset(
                "notifications", "templates", "email", f"{template_name}.py",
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

        # Defaults from kirak.json branding; a value the caller passes wins.
        template_params = dict(params.get('template_params') or {})
        _branding = getattr(_manifest, "branding", None)
        if _branding is not None:
            for _key, _default in (
                ("company_logo", _branding.logo),
                ("support_email", _branding.support_email),
                ("website_url", _branding.website_url),
            ):
                if not template_params.get(_key):
                    template_params[_key] = _default
        try:
            template_content = template_func(template_params)
        except ValueError as ve:
            raise KirakException(str(ve), code="TEMPLATE_PARAMS_ERROR", status_code=400)

        subject = template_content.get('subject', subject)
        html_body = template_content.get('html_body', html_body)
        text_body = template_content.get('text_body', text_body)

    # Attachments, with or without a template
    attachment_names = params.get('attachment_names', [])
    if params.get('attachments') and attachment_names:
        if not notifications.config.attachment_base_path:
            raise KirakException(
                "Attachment base path not configured. Set "
                "notifications.attachment_base_path in kirak.json",
                code="ATTACHMENT_BASE_PATH_NOT_CONFIGURED", status_code=500,
            )
        try:
            resolved_paths = [get_attachment_path(name, notifications.config.attachment_base_path) for name in attachment_names]
        except FileNotFoundError as e:  # the configured directory itself
            raise KirakException(str(e), code="ATTACHMENT_BASE_PATH_NOT_FOUND", status_code=500) from e
        except ValueError as e:  # a name that leaves attachment_base_path
            raise KirakException(str(e), code="INVALID_ATTACHMENT_PATHS", status_code=400) from e
        invalid = [p for p in resolved_paths if not os.path.exists(p)]
        if invalid:
            raise KirakException(
                f"Attachments not found: {', '.join([Path(p).name for p in invalid])}",
                code="INVALID_ATTACHMENT_PATHS", status_code=400,
            )
        attachments = resolved_paths

    if not subject:
        raise KirakException("Email subject is required", code="MISSING_SUBJECT", status_code=400)

    # A line break would start a new header (e.g. "\r\nBcc: ..."); providers refuse it, but late and as a 500.
    for field, value in (("to", to_email), ("from_email", from_email), ("subject", subject)):
        if "\r" in value or "\n" in value:
            raise KirakException(f"{field} must not contain a line break", code="INVALID_EMAIL_HEADER",
                                 status_code=400)

    try:
        provider = notifications._get_email_provider(params.get('provider'))

        # Build send kwargs; only include attachments if present so providers
        # that don't support attachments (e.g. SendGrid) are unaffected
        send_kwargs: Dict[str, Any] = dict(
            to_email=to_email,
            from_email=from_email,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )
        if attachments:
            send_kwargs['attachments'] = attachments

        provider_result = await provider.send(**send_kwargs)
        if not provider_result.get("success", True):
            raise KirakException(
                provider_result.get("error", "Email send failed"),
                code="PROVIDER_SEND_FAILED",
                status_code=500,
            )
        provider_result.pop("success", None)
        return create_success_response(data=provider_result)

    except ImportError as e:
        notifications.logger.error(f"Email provider not available: {str(e)}")
        raise KirakException(str(e), code="PROVIDER_NOT_AVAILABLE", status_code=500)
    except KirakException:
        raise
    except Exception as e:
        notifications.logger.error(f"Error sending email: {str(e)}", exc_info=True)
        raise provider_error("EMAIL_ERROR", KIND_UNEXPECTED) from e
