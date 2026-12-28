"""
Shared fixtures for all Kirak tests.

No real database is required -- all DB interactions are covered by the mock
classes below. Integration tests that need a real DB are tagged with
@pytest.mark.integration and skipped by default.
"""
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import bcrypt
import pytest

from tests.aws_fake import aws_env, fake_aws  # noqa: F401 (fixtures of the AWS contract tests)

# ---------------------------------------------------------------------------
# Pre-computed test hash (bcrypt cost 4 -- same algorithm, fast for CI)
# ---------------------------------------------------------------------------
_TEST_PASSWORD = "password123"
_TEST_BCRYPT_HASH = bcrypt.hashpw(_TEST_PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()


# ---------------------------------------------------------------------------
# Environment fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def set_test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject required secret env vars for every test so modules don't crash on import."""
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret-key-must-be-at-least-32-bytes!!")
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", "")  # not used in most tests


@pytest.fixture(autouse=True)
def _private_release_cache(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads this machine's Kirak release cache (it would add `update_available` to envelopes)."""
    from kirak.cli import update_notice

    path = tmp_path_factory.mktemp("release_cache") / "version_cache.json"
    monkeypatch.setattr(update_notice, "_cache_path", lambda: path)


# ---------------------------------------------------------------------------
# Async-safe mock DB helpers
# ---------------------------------------------------------------------------


class MockDialect:
    name = "mysql"
    supports_transactions = True

    def placeholder(self, index: int) -> str:
        return "%s"

    def quote_identifier(self, name: str) -> str:
        return "`" + name.replace("`", "``") + "`"

    def lock_rows(self, skip_locked: bool = False) -> str:
        return "FOR UPDATE SKIP LOCKED" if skip_locked else "FOR UPDATE"


class MockCursor:
    """Async context manager cursor that records executed queries."""

    def __init__(self, fetchone_result: Optional[Dict[str, Any]] = None):
        self.fetchone_result = fetchone_result
        self.executed: list = []

    async def execute(self, query: str, params: Any = None) -> None:
        self.executed.append((query, params))

    async def fetchone(self) -> Optional[Dict[str, Any]]:
        return self.fetchone_result

    async def __aenter__(self) -> "MockCursor":
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass


class MockTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: Any) -> None:
        pass


class MockConnection:
    def __init__(self, cursor: MockCursor):
        self._cursor = cursor

    def cursor(self) -> MockCursor:
        return self._cursor

    def transaction(self) -> MockTransaction:
        return MockTransaction()

    async def __aenter__(self) -> "MockConnection":
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass


class MockDB:
    """Minimal DB driver mock -- dialect + acquire()."""

    dialect = MockDialect()

    def __init__(self, fetchone_result: Optional[Dict[str, Any]] = None):
        self._cursor = MockCursor(fetchone_result)
        self._conn = MockConnection(self._cursor)

    def acquire(self) -> MockConnection:
        return self._conn


# ---------------------------------------------------------------------------
# Mock auth module (used by login / register / logout operation tests)
# ---------------------------------------------------------------------------


class MockKirak:
    """Mock kirak facade with configurable per-call responses."""

    def __init__(self) -> None:
        self._responses: Dict[str, Any] = {}
        from kirak.core.manifest import KirakManifest

        self.manifest = KirakManifest(base_url="http://localhost:8000")

    def configure(self, key: str, value: Any) -> None:
        self._responses[key] = value

    async def execute_query(
        self, query: str, params: Any = None, fetch: Optional[str] = None
    ) -> Any:
        val = self._responses.get("execute_query")
        if isinstance(val, list):
            return val.pop(0) if val else None
        return val

    async def exists(self, model: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        val = self._responses.get("exists", {"data": {"exists": False}})
        if isinstance(val, BaseException):
            raise val
        return val

    async def fetch(self, model: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self._responses.get(f"fetch:{model}", {"statusCode": 200, "data": []})

    async def create(self, model: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self._responses.get(f"create:{model}", {"statusCode": 200, "data": {"id": 1}})

    async def upsert(self, model: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self._responses.get(f"upsert:{model}", {"statusCode": 200, "data": {"id": 1}})

    async def update(self, model: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self._responses.get(f"update:{model}", {"statusCode": 200, "data": {"updated_count": 1}})

    async def destroy(self, model: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self._responses.get(f"destroy:{model}", {"statusCode": 200, "data": {"deleted_count": 1}})

    @property
    def db(self) -> MockDB:
        return MockDB()


class MockNotifications:
    def has_provider(self, channel: str) -> bool:
        return True

    async def send_email(self, params: Any = None) -> Dict[str, Any]:
        from kirak.core.error_response import create_success_response
        return create_success_response(data={"id": "mock-message-id"})

    async def send_sms(self, params: Any = None) -> Dict[str, Any]:
        from kirak.core.error_response import create_success_response
        return create_success_response(data={"id": "mock-message-id"})


class MockConfig:
    """Mirrors the real auth config object. Non-secrets use manifest defaults; secrets from env."""

    # Non-secrets: manifest defaults (kirak.json -> auth section)
    access_token_expire_hours: int = 1
    refresh_token_expire_days: int = 14
    refresh_token_reuse_interval_seconds: int = 10
    jwt_algorithm: str = "HS256"
    cookie_name: str = ""
    cookie_domain: str = ""

    @property
    def jwt_secret_key(self) -> Optional[str]:
        return os.getenv("KIRAK_AUTH_JWT_SECRET_KEY")


class MockAuth:
    def __init__(self) -> None:
        self.logger = logging.getLogger("kirak.test")
        self.db = MockDB()
        self.kirak = MockKirak()
        self.notifications = MockNotifications()
        self.config = MockConfig()
        self.mount_path = "/auth"
        self.model_name = "auth"
        self.hook_calls: List[Any] = []

    async def run_hooks(self, model_name: str, hook_type: str, payload: Any, current_user: Any) -> Any:
        self.hook_calls.append((hook_type, payload))
        return payload

    async def generate_verification_link(self, params: Any = None) -> Dict[str, Any]:
        return {"success": False, "error": "VERIFICATION_KEY_NOT_CONFIGURED"}


# ---------------------------------------------------------------------------
# Public fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_db() -> MockDB:
    return MockDB()


@pytest.fixture()
def mock_auth() -> MockAuth:
    return MockAuth()


@pytest.fixture()
def audit_events():
    """The security audit events emitted during the test, in order."""
    from kirak.monitoring.audit import set_audit_sink
    events = []
    set_audit_sink(events.append)
    yield events
    set_audit_sink(None)


@pytest.fixture()
def test_password() -> str:
    return _TEST_PASSWORD


@pytest.fixture()
def test_bcrypt_hash() -> str:
    return _TEST_BCRYPT_HASH


@pytest.fixture()
def sample_user(test_bcrypt_hash: str) -> Dict[str, Any]:
    """A fully-populated user dict suitable for login tests."""
    return {
        "id": 1,
        "email": "test@example.com",
        "password": test_bcrypt_hash,
        "first_name": "Test",
        "last_name": "User",
        "phone_number": None,
        "role": "user",
        "is_active": True,
        "is_verified": True,
        "last_login_at": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }


@pytest.fixture()
def check_http(monkeypatch: pytest.MonkeyPatch):
    """Answer the HTTP requests of provider credential checks (kirak.core.provider_check)
    in-process. Call it with a handler: request -> httpx.Response (or raise an httpx
    error); the returned list collects the requests."""
    import httpx

    from kirak.core import http as outbound

    real_client = outbound.client

    def use(handler):
        requests = []

        def record(request):
            requests.append(request)
            return handler(request)

        monkeypatch.setattr(outbound, "client",
                            lambda **kwargs: real_client(**{**kwargs, "transport": httpx.MockTransport(record)}))
        return requests
    return use
