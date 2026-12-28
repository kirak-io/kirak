"""
10. Custom Module -- Building and Registering a Module

This example shows how to build a custom module that integrates with Kirak's
module registry, giving it the same lazy-loading, hook, and logging behaviour
as the built-in modules (notifications, payments, ai, etc.).

After registering, the module is accessible as:
    kirak.reporting.generate_report(...)
    @kirak.reporting.hook("after_generate_report")

Two integration styles are shown:
    A. Registry (register_module) -- preferred for reusable modules
    B. Manual (on_kirak_ready)    -- fine for app-specific one-offs

kirak.json (required modules for this example):
    {
      "modules": ["reporting"]
    }

Note: "reporting" is accepted by Kirak because Kirak.register_module() is
called at import time (below), before create_kirak_app() runs. In your own
project, call register_module() in your app entry point before creating the app.
"""

# ==============================================================================
# Part 1 -- The Module
# (In a real project this lives in myapp/modules/reporting/)
# ==============================================================================

from kirak.core.base_module import BaseModule
from fastapi import APIRouter, Body, Request
from kirak.core.context import set_request_context
from typing import Any, Dict, Optional


# --- Operation function (lives outside the class) ----------------------------

async def _generate_report(module, model_name: str, params: dict, current_user: dict):
    """
    Called via dispatch(). Receives the module instance.
    Use module._kirak (the Kirak facade) for all data access -- never touch
    a raw connection pool directly.
    """
    report_type = params.get("type", "summary")
    user_id = current_user.get("user_id")

    module.logger.info("Generating '%s' report for user %s", report_type, user_id)

    # Model-based access via the Kirak facade (fetch, create, update, delete, etc.)
    result = await module._kirak.fetch("users", {"limit": params.get("limit", 10)})
    rows = result.get("data", [])

    # Raw SQL is also available when needed -- still through the Kirak facade:
    # rows = await module._kirak.execute_query("SELECT ...", (param,), fetch="all")

    return {
        "success": True,
        "data": {
            "report_type": report_type,
            "generated_by": user_id,
            "record_count": len(rows),
            "records": rows,
        }
    }


# --- Router ------------------------------------------------------------------

def _get_reporting_router(reporting):
    router = APIRouter()

    @router.post("/generate")
    async def generate_report(request: Request, payload: dict = Body(default={})):
        set_request_context(request)   # required for request ID / user ID in logs
        return await reporting.generate_report(payload)

    @router.get("/health")
    async def reporting_health():
        return {"module": "reporting", "status": "ok"}

    return router


# --- Module class ------------------------------------------------------------

class ReportingModule(BaseModule):
    """
    Example custom module demonstrating the Kirak module pattern.

    Access via: kirak.reporting
    """

    def __init__(self, kirak=None):
        # Set instance vars BEFORE super().__init__() -- _setup_module() runs inside it.
        # Receive the full Kirak facade so the module can use fetch(), create(),
        # execute_query(), etc. without touching a raw connection pool.
        self._kirak = kirak
        super().__init__()   # no db_pool, no slug= -- both handled below

    def _setup_module(self):
        # _setup_module runs BEFORE the logger is created.
        # Set self.slug here -- the logger and log file will use this name.
        # Do NOT call self.logger inside this method.
        self.slug = "reporting"
        self.model_name = "reporting"
        self._default_model = "reporting"   # enables @kirak.reporting.hook(...)
        self.operations = {
            "_generate_report": _generate_report,
        }

    async def generate_report(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Generate a report. Hooks fire automatically via dispatch()."""
        if not params:
            return {"success": False, "error": "MISSING_PARAMS", "status_code": 400}
        try:
            return await self.dispatch(self.model_name, "generate_report", params)
        except Exception as e:
            self.logger.error("Report generation failed: %s", e, exc_info=True)
            return {"success": False, "error": str(e), "status_code": 500}

    def router(self):
        return _get_reporting_router(self)


# ==============================================================================
# Part 2A -- Registry integration (preferred for reusable modules)
#
# Calling Kirak.register_module() makes this module:
#   - Accessible as kirak.reporting
#   - Accepted in "modules": ["reporting"] in kirak.json
#   - Lazy-loaded on first access (zero cost if never accessed)
#
# In a real project this block lives in myapp/modules/reporting/__init__.py
# ==============================================================================

from kirak.kirak_instance import Kirak


def _reporting_factory(k):
    """
    Factory receives the live Kirak instance (k) and returns the module instance.

    Pass k (the full Kirak facade) to the module -- not k.db or k._crud_engine.
    The facade exposes fetch(), create(), execute_query(), and every other
    operation the module might need, keeping modules decoupled from internals.

    Wire cross-module dependencies here if needed:
        k.auth.reporting = instance   # plug into auth flows
    """
    return ReportingModule(kirak=k)


Kirak.register_module("reporting", _reporting_factory)


# ==============================================================================
# Part 2B -- Manual integration (alternative for app-specific modules)
#
# Skip register_module() and wire the module in on_kirak_ready instead.
# Simpler for modules that only exist in one application.
# ==============================================================================

def _wire_reporting_manually(kirak):
    """Use this approach if you prefer not to use the registry."""
    kirak.reporting = ReportingModule(kirak=kirak)
    kirak.app.include_router(kirak.reporting.router(), prefix="/reporting")


# ==============================================================================
# Part 3 -- App setup
# ==============================================================================

from kirak import create_kirak_app
import logging

logging.basicConfig(level=logging.INFO)


def setup(kirak):
    """
    on_kirak_ready callback -- runs after Kirak initialises, before routers mount.
    Use this to register hooks on the module.
    """

    # Hook: runs automatically after every generate_report() call via dispatch()
    @kirak.reporting.hook("after_generate_report")
    async def log_report_generated(result):
        if result.get("success"):
            count = result.get("data", {}).get("record_count", 0)
            kirak.reporting.logger.info("Report generated -- %d records returned", count)
        return result   # always return; None passes payload through unchanged

    # Hook: runs before every generate_report() -- can modify or validate params
    @kirak.reporting.hook("before_generate_report")
    async def validate_report_params(payload):
        allowed_types = {"summary", "detailed", "daily", "weekly"}
        if payload.get("type", "summary") not in allowed_types:
            payload["type"] = "summary"
        return payload


# Style A: use the registry -- "reporting" in kirak.json modules makes kirak.reporting available
app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=setup,
)

# Style B alternative (comment out Style A and uncomment below):
# app = create_kirak_app(
#     models_path="./models/",
#     on_kirak_ready=_wire_reporting_manually,
# )


# ==============================================================================
# Part 4 -- Custom routes that use the module
# ==============================================================================

@app.get("/")
async def index():
    return {
        "example": "10_custom_module",
        "module": "reporting",
        "endpoints": {
            "POST /reporting/generate": "Generate a report (type, limit params)",
            "GET  /reporting/health":   "Module health check",
            "GET  /report-summary":     "Direct route using kirak.reporting",
        },
        "hooks": [
            "before_generate_report -- validates/coerces params",
            "after_generate_report  -- logs record count",
        ],
    }


@app.get("/report-summary")
async def report_summary():
    """Direct use of the registered module from a route."""
    kirak = app.get_kirak()
    return await kirak.reporting.generate_report({"type": "summary", "limit": 5})


# ==============================================================================
# Run
# ==============================================================================

if __name__ == "__main__":
    import uvicorn

    print("Starting Custom Module example...")
    print("Docs:            http://localhost:8000/docs")
    print("Generate report: POST http://localhost:8000/reporting/generate")
    print("Summary:         GET  http://localhost:8000/report-summary")
    print("")

    uvicorn.run("custom_module:app", host="0.0.0.0", port=8000, reload=True)
