from types import SimpleNamespace

from kirak.kirak_instance import Kirak


def _fake_kirak(enabled_modules):
    manifest = SimpleNamespace(modules=enabled_modules)
    crud_engine = SimpleNamespace(models={"bookings": {"table": "bookings"}})
    return SimpleNamespace(manifest=manifest, _crud_engine=crud_engine, auth=SimpleNamespace())


def test_link_modules_merges_only_enabled_module_models():
    """Scheduler/payments/notifications model tables must reach the CRUD
    engine's models dict -- otherwise their own route handlers' generic
    kirak.fetch(...) calls fail with "Model not found" even though the
    table exists (migrations already merge these; only the runtime CRUD
    engine was missing them)."""
    fake = _fake_kirak(["scheduler"])

    Kirak._link_modules(fake)

    assert "scheduler_jobs" in fake._crud_engine.models
    assert "transactions" not in fake._crud_engine.models
    assert "notifications" not in fake._crud_engine.models
    # developer/core models are preserved, not clobbered
    assert "bookings" in fake._crud_engine.models


def test_link_modules_merges_payments_and_notifications_together():
    fake = _fake_kirak(["payments", "notifications"])

    Kirak._link_modules(fake)

    assert "transactions" in fake._crud_engine.models
    assert "subscriptions" in fake._crud_engine.models
    assert "merchant_accounts" in fake._crud_engine.models
    assert "notifications" in fake._crud_engine.models
    assert "notification_preferences" in fake._crud_engine.models
    assert "scheduler_jobs" not in fake._crud_engine.models


def test_link_modules_no_optional_modules_leaves_only_core_and_auth():
    fake = _fake_kirak([])

    Kirak._link_modules(fake)

    assert "scheduler_jobs" not in fake._crud_engine.models
    assert "transactions" not in fake._crud_engine.models
    assert "notifications" not in fake._crud_engine.models
    # auth always merges in regardless of the modules list
    assert "users" in fake._crud_engine.models
    assert "auth_tokens" in fake._crud_engine.models


def test_link_modules_auth_wins_over_module_models_on_collision():
    """Precedence stays auth > module > core > developer even with the new
    module-models merge inserted between core and auth."""
    fake = _fake_kirak(["scheduler"])
    fake._crud_engine.models["users"] = {"table": "developer_users_would_lose"}

    Kirak._link_modules(fake)

    assert fake._crud_engine.models["users"]["table"] != "developer_users_would_lose"


def test_link_modules_merges_ai_models_when_ai_is_enabled():
    """ai/sessions.py reads and writes ai_conversations through the CRUD engine."""
    fake = _fake_kirak(["ai"])

    Kirak._link_modules(fake)

    assert "ai_conversations" in fake._crud_engine.models
    assert "kirak_rate_limits" in fake._crud_engine.models
