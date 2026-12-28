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

Models directory: ./models/ (transactions.json: users own their rows; the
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


# GraphQL aggregate: one row per payment status, with the count and the total amount.
# The transactions access rules decide which rows are summed (search rules).
TOTALS_BY_STATUS = """
query ($since: String) {
  transactions_aggregate(created_at: { gte: $since }, groupBy: "payment_status") {
    payment_status
    count
    sum { amount }
  }
}
"""

TOTALS_BY_SERVICE = """
query ($since: String) {
  transactions_aggregate(payment_status: "completed", created_at: { gte: $since }, groupBy: "payment_service") {
    payment_service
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
    """Totals of the caller's own transactions over the last `days` days.

    The query has no user filter: the transactions rule
    `user_id = {user_id}` limits it to the caller's rows.
    """
    kirak = request.app.state.kirak
    async with as_caller(request):
        result = await kirak.graphql({"query": TOTALS_BY_STATUS, "variables": {"since": _since(days)}})
    return {"days": days, "by_status": [
        {"status": r["payment_status"], "count": r["count"], "amount": r["sum_amount"]}
        for r in _rows(result, "transactions_aggregate")
    ]}


@app.get("/api/me/transactions/recent", summary="My latest transactions", tags=["me"])
async def my_recent_transactions(request: Request, limit: int = 10):
    """The caller's latest transactions, newest first -- the same access rules as
    POST /transactions/fetch, plus field rules (payment_meta stays hidden)."""
    kirak = request.app.state.kirak
    async with as_caller(request):
        return await kirak.fetch("transactions", {"limit": min(limit, 50), "order_by": "-created_at"})


# ==================== An admin report ====================

@app.get("/api/reports/revenue", summary="Revenue by payment service", tags=["reports"])
async def revenue_report(request: Request, days: int = 30):
    """Completed revenue per payment service. Admins only.

    The role check makes the endpoint admin-only; the access rules still apply to
    the query (an admin rule without a condition sees every row).
    """
    kirak = request.app.state.kirak
    async with as_caller(request) as caller:
        if caller.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Admins only")
        result = await kirak.graphql({"query": TOTALS_BY_SERVICE, "variables": {"since": _since(days)}})
    return {"days": days, "by_service": [
        {"service": r["payment_service"], "count": r["count"],
         "amount": r["sum_amount"], "net_amount": r["sum_net_amount"]}
        for r in _rows(result, "transactions_aggregate")
    ]}


if __name__ == "__main__":
    import uvicorn

    print("Starting Custom Routes Example...")
    print("API docs: http://localhost:8000/docs")
    print("")

    uvicorn.run("custom_routes:app", host="0.0.0.0", port=8000, reload=True)
