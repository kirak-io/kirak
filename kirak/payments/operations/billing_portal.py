# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""get_billing_portal operation."""

from typing import Any, Dict, Optional

from kirak.core.exceptions import KirakException

from ._authorize import authorize
from ._errors import unexpected_error


async def _get_billing_portal(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("user_id is required", code="MISSING_PARAMS", status_code=400)
    authorize(payments, current_user, params.get("user_id"))
    try:
        provider = payments._get_provider(params.get("provider"))
        return await provider.get_billing_portal(params)
    except KirakException:
        raise
    except Exception as e:
        raise unexpected_error(payments, "PORTAL_ERROR", "get_billing_portal", e)
