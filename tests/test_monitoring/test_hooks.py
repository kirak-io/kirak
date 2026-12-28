# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/monitoring/hooks.py -- step-level timing + sampling."""

from unittest.mock import MagicMock

import pytest

import kirak.monitoring.hooks as hooks_module
from kirak.core.base_module import BaseModule
from kirak.middleware.request_context import clear_request_context, set_request_id
from kirak.monitoring.hooks import (
    _CRUD_OPERATIONS,
    _register_module_step_hooks,
    _sampled_in,
    register_step_hooks,
)


class FakeKirak:
    """Routes on()/run_hooks() through a real BaseModule so tests
    exercise the actual asyncio.wait_for()-per-hook execution path -- that
    wrapping is what breaks a naive ContextVar handoff between before_<op>
    and after_<op> (see hooks.py's module docstring).

    modules optionally attaches fake single-purpose modules (see
    _make_module below) the way kirak_instance.py does: one attribute per
    slug, plus the enabled_modules list _register_module_step_hooks reads."""

    def __init__(self, model_names, modules=None):
        self.models = {name: {} for name in model_names}
        self._engine = BaseModule(slug="test-hooks-engine")
        self.enabled_modules = list((modules or {}).keys())
        for slug, module in (modules or {}).items():
            setattr(self, slug, module)

    def on(self, model_name):
        return self._engine.on(model_name)

    async def run_hooks(self, model_name, hook_type, payload):
        return await self._engine.run_hooks(model_name, hook_type, payload, {})


def _make_module(slug, operation_names):
    """A BaseModule configured like a single-purpose module (Payments,
    Notifications, Storage, AI, ...): _default_model set and an operations
    dict populated, the same two attributes .hook() itself requires -- so
    it's discoverable and hookable exactly the way
    _register_module_step_hooks expects a real module to be."""
    module = BaseModule(slug=slug)
    module._default_model = slug
    module.operations = {"_" + name: (lambda *a: None) for name in operation_names}
    return module


async def _run_one_module_dispatch(module, operation, request_id):
    """Same before_hook -> operation -> after_hook sequence as
    _run_one_dispatch, but through a module's own run_hooks() (what
    dispatch() actually calls on self), not the CRUD engine's."""
    set_request_id(request_id)
    try:
        payload = await module.run_hooks(module._default_model, "before_" + operation, None, {})
        return await module.run_hooks(module._default_model, "after_" + operation, payload, {})
    finally:
        clear_request_context()


def _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=500):
    monitoring = MagicMock()
    monitoring.config.sample_rate = sample_rate
    monitoring.config.slow_request_threshold_ms = slow_request_threshold_ms
    return monitoring


@pytest.fixture(autouse=True)
def _clear_step_starts():
    """_step_starts and the db/provider timing stacks are module-level
    state, shared across the whole pytest session -- isolate each test from
    leftovers any other test (deliberately, in the leak test below, or
    accidentally on a failure) left behind."""
    import kirak.core.utils.provider_timing as provider_timing_module
    import kirak.core.utils.query_timing as query_timing_module

    hooks_module._step_starts.clear()
    query_timing_module._db_time._stacks.clear()
    query_timing_module._db_time._started_at.clear()
    provider_timing_module._provider_time._stacks.clear()
    provider_timing_module._provider_time._started_at.clear()
    yield
    hooks_module._step_starts.clear()
    query_timing_module._db_time._stacks.clear()
    query_timing_module._db_time._started_at.clear()
    provider_timing_module._provider_time._stacks.clear()
    provider_timing_module._provider_time._started_at.clear()


def _fake_perf_counter(monkeypatch, values):
    """Each call to time.perf_counter() inside hooks.py returns the next value."""
    remaining = list(values)

    def fake():
        return remaining.pop(0)

    monkeypatch.setattr(hooks_module.time, "perf_counter", fake)


async def _run_one_dispatch(kirak, model_name, operation, request_id):
    """Simulate dispatch()'s before_hook -> operation -> after_hook sequence
    via the real BaseModule.run_hooks(), not by calling hook closures directly."""
    set_request_id(request_id)
    try:
        payload = await kirak.run_hooks(model_name, "before_" + operation, None)
        return await kirak.run_hooks(model_name, "after_" + operation, payload)
    finally:
        clear_request_context()


class TestRegistration:
    def test_registers_one_pair_per_model_per_operation(self):
        kirak = FakeKirak(["users", "posts"])
        monitoring = _make_monitoring()

        count = register_step_hooks(kirak, monitoring)

        assert count == len(kirak.models) * len(_CRUD_OPERATIONS)
        for model_name in kirak.models:
            for operation in _CRUD_OPERATIONS:
                assert len(kirak._engine.hooks[model_name]["before_" + operation]) == 1
                assert len(kirak._engine.hooks[model_name]["after_" + operation]) == 1

    def test_zero_models_registers_nothing(self):
        kirak = FakeKirak([])
        monitoring = _make_monitoring()
        assert register_step_hooks(kirak, monitoring) == 0


class TestModuleRegistration:
    """_register_module_step_hooks -- the other single-purpose modules
    (Payments, Notifications, Storage, AI, ...), discovered generically off
    enabled_modules + each module's own _default_model/operations."""

    def test_registers_one_pair_per_module_operation(self):
        payments = _make_module("payments", ["initiate_payment", "webhook"])
        kirak = FakeKirak([], modules={"payments": payments})
        monitoring = _make_monitoring()

        count = _register_module_step_hooks(kirak, monitoring)

        assert count == 2
        assert len(payments.hooks["payments"]["before_initiate_payment"]) == 1
        assert len(payments.hooks["payments"]["after_initiate_payment"]) == 1
        assert len(payments.hooks["payments"]["before_webhook"]) == 1
        assert len(payments.hooks["payments"]["after_webhook"]) == 1

    async def test_auth_is_timed_though_never_listed_in_enabled_modules(self, monkeypatch):
        """Auth is always on, so kirak.json "modules" never names it."""
        auth = _make_module("auth", ["register", "login"])
        kirak = FakeKirak([])
        kirak.auth = auth
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)

        assert _register_module_step_hooks(kirak, monitoring) == 2
        _fake_perf_counter(monkeypatch, [0.0, 0.02])
        await _run_one_module_dispatch(auth, "register", "r1")

        record = monitoring.enqueue_step.call_args[0][0]
        assert (record["module"], record["step"]) == ("auth", "register")

    def test_auth_listed_in_enabled_modules_is_registered_once(self):
        auth = _make_module("auth", ["register"])
        kirak = FakeKirak([], modules={"auth": auth})
        monitoring = _make_monitoring()

        assert _register_module_step_hooks(kirak, monitoring) == 1

    def test_module_with_no_operations_is_skipped(self):
        """Matches Scheduler: worker/queue-driven, no operations dict, so
        there's nothing to time -- not an error."""
        scheduler = BaseModule(slug="scheduler")
        scheduler._default_model = "scheduler_jobs"  # set, but operations stays {}
        kirak = FakeKirak([], modules={"scheduler": scheduler})
        monitoring = _make_monitoring()

        assert _register_module_step_hooks(kirak, monitoring) == 0

    def test_monitoring_itself_is_never_instrumented(self):
        monitoring = _make_monitoring()
        monitoring.slug = "monitoring"
        fake_monitoring_module = _make_module("monitoring", ["ignored_op"])
        kirak = FakeKirak([], modules={"monitoring": fake_monitoring_module})

        assert _register_module_step_hooks(kirak, monitoring) == 0

    def test_unresolvable_slug_is_skipped_not_an_error(self):
        kirak = FakeKirak([])
        kirak.enabled_modules = ["nonexistent"]
        monitoring = _make_monitoring()

        assert _register_module_step_hooks(kirak, monitoring) == 0

    async def test_module_dispatch_enqueues_step_labeled_with_module_slug(self, monkeypatch):
        payments = _make_module("payments", ["initiate_payment"])
        kirak = FakeKirak([], modules={"payments": payments})
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)
        _register_module_step_hooks(kirak, monitoring)
        _fake_perf_counter(monkeypatch, [0.0, 0.01])

        await _run_one_module_dispatch(payments, "initiate_payment", "r1")

        monitoring.enqueue_step.assert_called_once()
        record = monitoring.enqueue_step.call_args[0][0]
        assert record == {
            "request_id": "r1", "module": "payments", "step": "initiate_payment",
            "duration_ms": pytest.approx(10.0), "status": "success",
            "cache_status": None, "db_duration_ms": 0.0, "provider_duration_ms": 0.0,
        }

    def test_register_step_hooks_counts_both_crud_and_module_pairs(self):
        payments = _make_module("payments", ["initiate_payment"])
        kirak = FakeKirak(["users"], modules={"payments": payments})
        monitoring = _make_monitoring()

        count = register_step_hooks(kirak, monitoring)

        assert count == len(_CRUD_OPERATIONS) + 1


class TestSampling:
    def test_sampled_in_is_stable_for_same_request_id(self):
        results = {_sampled_in("abc-123", 0.5) for _ in range(20)}
        assert len(results) == 1  # same answer every call

    def test_sample_rate_1_always_included(self):
        assert _sampled_in("any-id", 1.0) is True

    def test_sample_rate_0_always_excluded(self):
        assert _sampled_in("any-id", 0.0) is False

    def test_missing_request_id_is_always_included(self):
        # Script-mode dispatch() has no request_id to hash against.
        assert _sampled_in(None, 0.0) is True
        assert _sampled_in("", 0.0) is True


class TestBeforeAfterHookFlow:
    async def test_hooks_return_none_never_mutate_payload(self):
        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring()
        register_step_hooks(kirak, monitoring)

        set_request_id("r1")
        try:
            before_result = await kirak.run_hooks("users", "before_create", {"x": 1})
            after_result = await kirak.run_hooks("users", "after_create", {"x": 1})
        finally:
            clear_request_context()

        assert before_result == {"x": 1}  # hook returned None -> payload passed through unchanged
        assert after_result == {"x": 1}

    async def test_enqueues_step_when_sampled_in(self, monkeypatch):
        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)
        register_step_hooks(kirak, monitoring)
        _fake_perf_counter(monkeypatch, [0.0, 0.01])  # 10ms operation

        await _run_one_dispatch(kirak, "users", "create", "r1")

        monitoring.enqueue_step.assert_called_once()
        record = monitoring.enqueue_step.call_args[0][0]
        assert record == {
            "request_id": "r1", "module": "users", "step": "create",
            "duration_ms": pytest.approx(10.0), "status": "success",
            "cache_status": None, "db_duration_ms": 0.0, "provider_duration_ms": 0.0,
        }

    async def test_slow_request_overrides_sampling_exclusion(self, monkeypatch):
        kirak = FakeKirak(["users"])
        # sample_rate=0.0 -> _sampled_in always False regardless of request_id.
        monitoring = _make_monitoring(sample_rate=0.0, slow_request_threshold_ms=5.0)
        register_step_hooks(kirak, monitoring)
        _fake_perf_counter(monkeypatch, [0.0, 0.05])  # 50ms, above the 5ms threshold

        await _run_one_dispatch(kirak, "users", "create", "r1")

        monitoring.enqueue_step.assert_called_once()

    async def test_fast_request_excluded_when_sampled_out(self, monkeypatch):
        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring(sample_rate=0.0, slow_request_threshold_ms=500)
        register_step_hooks(kirak, monitoring)
        _fake_perf_counter(monkeypatch, [0.0, 0.001])  # 1ms, below threshold

        await _run_one_dispatch(kirak, "users", "create", "r1")

        monitoring.enqueue_step.assert_not_called()

    async def test_after_hook_without_before_hook_is_a_noop(self):
        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring()
        register_step_hooks(kirak, monitoring)

        set_request_id("r-orphan")
        try:
            result = await kirak.run_hooks("users", "after_create", {"id": 1})
        finally:
            clear_request_context()

        assert result == {"id": 1}
        monitoring.enqueue_step.assert_not_called()

    async def test_different_models_in_same_request_do_not_clobber_each_other(self, monkeypatch):
        kirak = FakeKirak(["users", "posts"])
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)
        register_step_hooks(kirak, monitoring)

        _fake_perf_counter(monkeypatch, [0.0, 0.01])
        await _run_one_dispatch(kirak, "users", "create", "r1")
        _fake_perf_counter(monkeypatch, [0.0, 0.02])
        await _run_one_dispatch(kirak, "posts", "update", "r1")

        assert monitoring.enqueue_step.call_count == 2
        first, second = (c.args[0] for c in monitoring.enqueue_step.call_args_list)
        assert first["module"] == "users" and first["duration_ms"] == pytest.approx(10.0)
        assert second["module"] == "posts" and second["duration_ms"] == pytest.approx(20.0)

    async def test_failed_operation_leaves_no_permanent_leak(self, monkeypatch):
        """before_hook runs, the operation fails so after_hook never does --
        the stale-entry purge must still reclaim that slot eventually."""
        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring()
        register_step_hooks(kirak, monitoring)

        set_request_id("r-failed")
        try:
            await kirak.run_hooks("users", "before_create", {"id": 1})
        finally:
            clear_request_context()

        assert len(hooks_module._step_starts) == 1

        # Simulate time passing well beyond the staleness window, then run
        # any before_hook elsewhere -- its purge pass must sweep the orphan.
        monkeypatch.setattr(
            hooks_module.time, "perf_counter",
            lambda: list(hooks_module._step_starts.values())[0] + hooks_module._STALE_ENTRY_SECONDS + 1,
        )
        set_request_id("r-other")
        try:
            await kirak.run_hooks("users", "before_fetch", {"id": 2})
        finally:
            clear_request_context()

        remaining_keys = [k for k in hooks_module._step_starts if k[0] == "r-failed"]
        assert remaining_keys == []


class TestDbAndProviderTiming:
    """db_duration_ms/provider_duration_ms in the enqueue_step payload, including the
    nested-dispatch fix."""

    async def test_db_time_during_operation_is_recorded_on_its_step(self):
        from kirak.core.utils.query_timing import record_db_time

        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)
        register_step_hooks(kirak, monitoring)

        set_request_id("r1")
        try:
            await kirak.run_hooks("users", "before_fetch", None)
            record_db_time(7.0)
            await kirak.run_hooks("users", "after_fetch", None)
        finally:
            clear_request_context()

        record = monitoring.enqueue_step.call_args[0][0]
        assert record["db_duration_ms"] == 7.0

    async def test_provider_time_during_operation_is_recorded_on_its_step(self):
        from kirak.core.utils.provider_timing import record_provider_time

        kirak = FakeKirak(["users"])
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)
        register_step_hooks(kirak, monitoring)

        set_request_id("r1")
        try:
            await kirak.run_hooks("users", "before_fetch", None)
            record_provider_time(9.0)
            await kirak.run_hooks("users", "after_fetch", None)
        finally:
            clear_request_context()

        record = monitoring.enqueue_step.call_args[0][0]
        assert record["provider_duration_ms"] == 9.0

    async def test_nested_dispatch_db_time_folds_into_outer_step(self):
        """Regression test for the flat-accumulator bug:
        an outer operation's db_duration_ms must include DB time from a
        nested dispatch (e.g. Payments calling
        payments._kirak.fetch(...) internally), not lose whatever it
        accumulated before the nested call started."""
        from kirak.core.utils.query_timing import record_db_time

        kirak = FakeKirak(["users", "posts"])
        monitoring = _make_monitoring(sample_rate=1.0, slow_request_threshold_ms=99999)
        register_step_hooks(kirak, monitoring)

        set_request_id("r1")
        try:
            await kirak.run_hooks("users", "before_fetch", None)   # outer
            record_db_time(4.0)

            await kirak.run_hooks("posts", "before_fetch", None)   # nested
            record_db_time(5.0)
            await kirak.run_hooks("posts", "after_fetch", None)

            record_db_time(2.0)
            await kirak.run_hooks("users", "after_fetch", None)    # outer
        finally:
            clear_request_context()

        nested_record, outer_record = (c.args[0] for c in monitoring.enqueue_step.call_args_list)
        assert nested_record["module"] == "posts" and nested_record["db_duration_ms"] == 5.0
        assert outer_record["module"] == "users" and outer_record["db_duration_ms"] == 11.0
