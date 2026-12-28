# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""ensure_plan: create the gateway-side subscription plan a checkout charges.

Off unless kirak.json sets payments.plan_catalog: the operation creates billable objects on the
account, and an app that manages its plans in the gateway's dashboard should not be able to make
more of them by accident.
"""

from typing import Any, Optional

from kirak.core.exceptions import KirakException

from ..providers.capabilities import SupportsPlanCatalog
from ._authorize import authorize
from .capabilities import _not_supported, _run

# Without any of these a plan cannot be created, and a gateway's own refusal would name its
# field rather than Kirak's.
REQUIRED_FIELDS = ("key", "name", "amount", "currency", "interval")


async def _ensure_plan(
    payments, model_name: str, params: Optional[dict[str, Any]], current_user: Any = None
) -> dict[str, Any]:
    if not params:
        raise KirakException("Plan parameters are required", code="MISSING_PARAMS", status_code=400)
    if not payments.plan_catalog:
        raise KirakException(
            "Creating gateway plans is off: set payments.plan_catalog to true in kirak.json",
            code="PLAN_CATALOG_DISABLED", status_code=403,
        )
    for field in REQUIRED_FIELDS:
        if params.get(field) in (None, ""):
            raise KirakException(f"{field} is required", code="MISSING_PLAN_FIELD", status_code=400)
    authorize(payments, current_user, None)
    provider = payments._get_provider(params.get("provider"))
    if not isinstance(provider, SupportsPlanCatalog):
        raise _not_supported(provider, "creating gateway plans")
    return await _run(payments, "ensure_plan", "PLAN_ERROR", lambda: provider.ensure_plan(params))
