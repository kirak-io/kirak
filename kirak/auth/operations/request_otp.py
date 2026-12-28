# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Dict, Any
from fastapi import HTTPException
from kirak.core.error_response import create_success_response
from kirak.core.redact import payload_shape
from kirak.core.exceptions import KirakException
from ..utils.otp import PURPOSE_SIGN_IN, issue_code, require_sign_in_channel, sign_in_destination

async def _request_otp(auth, model_name: str, params: Dict[str, Any] | None = None, current_user = None) -> Dict[str, Any]:
    """
    Send a one-time sign-in code by SMS or email (kirak.json auth.code_sign_in).

    Expected params, one of:
    - phone_number: str - Phone number in E.164 format; the code is texted
    - email: str - Email address; the code is emailed

    The answer is the same whether or not the phone or address has an account.
    """
    auth.logger.debug(f"[REQUEST_OTP] Initial params {payload_shape(params)}")

    channel, destination = sign_in_destination(params or {})
    require_sign_in_channel(auth, channel)

    try:
        await issue_code(auth, channel, destination, PURPOSE_SIGN_IN)
        return create_success_response(data={}, message="OTP sent successfully")

    except (HTTPException, KirakException):
        raise

    except Exception as e:
        auth.logger.error(f"[REQUEST_OTP] Error: {str(e)}")
        raise KirakException("An unexpected error occurred while sending the OTP",
                             code="INTERNAL_ERROR", status_code=500)
