"""
4. Custom Routes - Endpoints Beyond CRUD, Secured by Kirak

This example shows how to add your own FastAPI routes to a Kirak app without
going around Kirak's security. Perfect for: dashboards, reports, workflows
that are not plain CRUD on one model.

Patterns demonstrated:
- Running a route as its caller: Kirak sets the caller only in its own routes,
  so a custom route looks the caller up and sets it before calling Kirak.
  Without that, every Kirak call in the route runs as guest.
- Aggregates with kirak.graphql() -- sums, counts, grouping -- which apply the
  model's access rules. Never raw SQL: it skips access rules and hooks.
- Row-level security doing the filtering: the same query returns a user's own
  rows and an admin's view of all rows.
- summary= and tags= so the routes are described in GET /docs.

Models directory: ./models/ (orders.json: users own their rows; the
"search" rules there cover the aggregates).
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Dict

from fastapi import HTTPException, Request

from kirak import create_kirak_app
from kirak.core.context import reset_user_context, set_user_context

app = create_kirak_app(
    models_path="./models/",
)


@asynccontextmanager
async def as_caller(request: Request) -> AsyncIterator[Dict]:
    """Run the Kirak calls inside the block as the request's caller.

    Kirak resolves the caller (token or API key) and rejects a missing or invalid
    credential; the model's access rules then apply to every call in the block.
    """
    kirak = request.app.state.kirak
    caller = (await kirak.auth.get_current_user({"request": request})).get("data") or {}
    token = set_user_context(caller)
    try:
        yield caller
    finally:
        reset_user_context(token)


# GraphQL aggregate: one row per order status, with the count and the total amount.
# The orders access rules decide which rows are summed (search rules).
TOTALS_BY_STATUS = """
query ($since: String) {
  orders_aggregate(created_at: { gte: $since }, groupBy: "status") {
    status
    count
    sum { amount }
  }
}
"""

TOTALS_BY_CHANNEL = """
query ($since: String) {
  orders_aggregate(status: "completed", created_at: { gte: $since }, groupBy: "channel") {
    channel
    count
    sum { amount net_amount }
  }
}
"""


def _since(days: int) -> datetime:
    """Cut-off for the report. A datetime, not a string: kirak.graphql() is called in-process,
    and Kirak's timestamp columns hold UTC."""
    return datetime.now(timezone.utc) - timedelta(days=days)


def _rows(result: Dict, root: str) -> list:
    return (result.get("data") or {}).get(root) or []


# ==================== A user's own dashboard ====================

@app.get("/api/me/spending", summary="My spending by status", tags=["me"])
async def my_spending(request: Request, days: int = 30):
    """Totals of the caller's own orders over the last `days` days.

    The query has no user filter: the orders rule
    `user_id = {user_id}` limits it to the caller's rows.
    """
    kirak = request.app.state.kirak
    async with as_caller(request):
        result = await kirak.graphql({"query": TOTALS_BY_STATUS, "variables": {"since": _since(days)}})
    return {"days": days, "by_status": [
        {"status": r["status"], "count": r["count"], "amount": r["sum_amount"]}
        for r in _rows(result, "orders_aggregate")
    ]}


@app.get("/api/me/orders/recent", summary="My latest orders", tags=["me"])
async def my_recent_orders(request: Request, limit: int = 10):
    """The caller's latest orders, newest first -- the same access rules as
    POST /orders/fetch, plus field rules (internal_note stays hidden)."""
    kirak = request.app.state.kirak
    async with as_caller(request):
        return await kirak.fetch("orders", limit=min(limit, 50), order_by="-created_at")


# ==================== An admin report ====================

@app.get("/api/reports/revenue", summary="Revenue by sales channel", tags=["reports"])
async def revenue_report(request: Request, days: int = 30):
    """Completed revenue per sales channel. Admins only.

    The role check makes the endpoint admin-only; the access rules still apply to
    the query (an admin rule without a condition sees every row).
    """
    kirak = request.app.state.kirak
    async with as_caller(request) as caller:
        if caller.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Admins only")
        result = await kirak.graphql({"query": TOTALS_BY_CHANNEL, "variables": {"since": _since(days)}})
    return {"days": days, "by_channel": [
        {"channel": r["channel"], "count": r["count"],
         "amount": r["sum_amount"], "net_amount": r["sum_net_amount"]}
        for r in _rows(result, "orders_aggregate")
    ]}


if __name__ == "__main__":
    import uvicorn

    print("Starting Custom Routes Example...")
    print("API docs: http://localhost:8000/docs")
    print("")

    uvicorn.run("custom_routes:app", host="0.0.0.0", port=8000, reload=True)
