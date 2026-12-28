"""Log lines and monitoring records of a request carry the signed-in caller's user ID."""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from kirak.auth.operations.get_current_user import get_auth_dependency
from kirak.middleware.logging_filter import RequestContextFilter
from kirak.middleware.request_context import RequestContextMiddleware, get_user_id


def _app(seen):
    auth = MagicMock()
    logger = logging.getLogger("kirak.test_log_user_id")
    logger.addFilter(RequestContextFilter())

    class Capture(logging.Handler):
        def emit(self, record):
            seen["log"] = record.user_id

    logger.addHandler(Capture())
    logger.setLevel(logging.INFO)

    class AfterResponse(BaseHTTPMiddleware):
        """Where the monitoring middleware reads it: after the route, in another task."""
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            seen["after"] = get_user_id()
            return response

    app = FastAPI()
    app.add_middleware(AfterResponse)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/me")
    async def me(request: Request):
        await get_auth_dependency(auth)(None, request)
        logger.info("handled")
        return {}

    return app


def test_a_signed_in_caller_is_in_the_log_and_after_the_response():
    seen = {}
    user = {"success": True, "data": {"user_id": 42, "role": "user"}, "status_code": 200}
    with patch("kirak.auth.operations.get_current_user._authenticate_bearer", AsyncMock(return_value=user)):
        TestClient(_app(seen)).get("/me", headers={"Authorization": "Bearer a.jwt.token"})
    assert seen == {"log": "42", "after": "42"}


def test_a_guest_has_none():
    seen = {}
    TestClient(_app(seen)).get("/me")
    assert seen == {"log": "-", "after": None}
