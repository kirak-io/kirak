# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Example agent tools for the customer-support agent.

Import your app's kirak instance and use @kirak.agent("name").tool to declare
and register tools scoped to a named agent.

Tools must accept ctx: RunContext[KirakDeps] as their first parameter to access
per-request context (current_user, kirak instance, app-specific state).
"""

from pydantic_ai import RunContext

from kirak.ai import KirakDeps
from myapp import kirak  # replace with your app's kirak instance


@kirak.agent("customer-support").tool
async def get_order(ctx: RunContext[KirakDeps], order_id: str) -> dict:
    """Look up an order by ID. Returns order status and total."""
    # In production: query your database
    return {"id": order_id, "status": "shipped", "total": 49.99, "items": 2}


async def process_refund(ctx: RunContext[KirakDeps], order_id: str, amount: float) -> dict:
    """Process a refund for an order. Requires human confirmation before execution."""
    # In production: call your payments/orders service
    return {"refund_id": f"ref-{order_id}", "amount": amount, "status": "processed"}


# The bare decorator takes no options, so a tool that needs requires_confirmation
# (the run pauses until the caller approves the call) is registered with a call.
kirak.agent("customer-support").tool(process_refund, requires_confirmation=True)

# A Kirak operation needs no Python: offer it in agents/customer-support.json.
#   "tools": {"payments.refund_payment": {"requires_confirmation": true}}
