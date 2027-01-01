"""
Example 13: Monitoring & Observability (RED metrics)

Demonstrates the Kirak monitoring module:

  - Enabling 'monitoring' alongside 'scheduler' in create_kirak_app()
  - Per-request RED metrics captured automatically (no code needed)
  - Per-operation step timing via the existing CRUD hook pipeline
  - Unhandled exceptions landing in request_errors, visible via /trace
  - Querying aggregates (/monitoring/summary), OpenMetrics text
    (/monitoring/metrics), and a single request's full timeline
    (/monitoring/trace/{request_id})
  - The bearer-token auth every /monitoring/* endpoint except /ping requires

See docs/reference/monitoring.md for every setting and endpoint.

Prerequisites:
    pip install "kirak[monitoring]"  # the scheduler's database backend needs no extra

kirak.json (required modules for this example):
    {
      "modules": ["monitoring", "scheduler"],
      "monitoring": {
        "retention_days": 7,
        "batch_interval_seconds": 5
      }
    }

Environment variables (add to .env):
    KIRAK_MONITORING_INGESTION_KEY=some-long-random-shared-secret
"""

from fastapi import HTTPException
from kirak import create_kirak_app

app = create_kirak_app(
    models_path="./models/",
)


# -- A route with no special handling -- the middleware times it for free ---

@app.get("/api/slow")
async def slow_endpoint():
    """Every request through this route is captured in http_requests
    automatically -- MonitoringMiddleware is registered unconditionally and
    no-ops until 'monitoring' is in modules. No code change needed here."""
    import asyncio
    await asyncio.sleep(0.1)
    return {"message": "done"}


# -- A route that demonstrates request_errors capture -----------------------

@app.get("/api/crash")
async def crash_endpoint():
    """Raises an unhandled exception on purpose. MonitoringMiddleware's
    outermost try/except catches it, records it in request_errors (with the
    full traceback), then re-raises -- the app's normal 500 response still
    happens. Fetch the X-Request-ID from the response headers and look it
    up via GET /monitoring/trace/{request_id} to see it."""
    raise RuntimeError("Something went wrong on purpose, for the demo")


# -- A route that demonstrates the expected-error boundary ------------------

@app.get("/api/not-found-demo")
async def not_found_demo():
    """KirakException subclasses (and FastAPI's own HTTPException) are
    caught by their registered exception handlers before they ever reach
    MonitoringMiddleware's try/except -- so this does NOT create a
    request_errors row. It's already visible via http_requests.status_code
    on its own. This is intended: request_errors holds unhandled
    exceptions only."""
    raise HTTPException(status_code=404, detail="Nothing here on purpose")


# -- CRUD operations on 'users' automatically get step timing ---------------
#
# No code needed here either: MonitoringModule.start() registers a
# before_<op>/after_<op> hook pair for every model x operation at app
# startup (kirak/monitoring/hooks.py). Every GET/POST/etc. against
# /users/fetch, /users/create, etc. produces a request_steps row, subject to
# sample_rate and slow_request_threshold_ms (docs/reference/monitoring.md).


# -- Inspecting the data without leaving this file ---------------------------
#
# Run this app, generate some traffic, then:
#
#   curl localhost:8000/monitoring/ping
#   -> 200, no auth required
#
#   curl localhost:8000/monitoring/metrics
#   -> 401, no token
#
#   curl -H "Authorization: Bearer $KIRAK_MONITORING_INGESTION_KEY" \
#        localhost:8000/monitoring/metrics
#   -> OpenMetrics text
#
#   curl -H "Authorization: Bearer $KIRAK_MONITORING_INGESTION_KEY" \
#        localhost:8000/monitoring/summary
#   -> {"window_seconds": 300, "request_count": ..., "rps": ..., ...}
#
#   curl -i localhost:8000/api/crash
#   -> note the X-Request-ID response header, then:
#
#   curl -H "Authorization: Bearer $KIRAK_MONITORING_INGESTION_KEY" \
#        localhost:8000/monitoring/trace/<that-request-id>
#   -> {"request": {...}, "steps": [...], "errors": [{"exception": "RuntimeError", ...}], "logs": [...]}
#
# The shared log file (logs/kirak.log by default) is the same one every
# Kirak app writes regardless of monitoring being enabled
# -- `tail -f logs/kirak.log` while this app runs.


if __name__ == "__main__":
    import uvicorn

    print("Starting Kirak API with monitoring...")
    print("Docs: http://localhost:8000/docs")
    print("")

    uvicorn.run("monitoring:app", host="0.0.0.0", port=8000, reload=True)
