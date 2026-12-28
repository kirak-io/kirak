# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/core/providers.py -- ProviderRegistry and ProviderSet."""

import json
import sys
import threading
import types
from abc import ABC
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core import providers as providers_module
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.providers import ProviderRegistry, ProviderSet


class _Base(ABC):
    SECRET_FIELDS = ()

    def __init__(self, config, module=None):
        self.config = config
        self.module = module


class _Local(_Base):
    pass


class _Cloud(_Base):
    SECRET_FIELDS = ("access_key", "secret_key")


class _NotAProvider:
    pass


# ---------------------------------------------------------------------------
# Entry point fakes
# ---------------------------------------------------------------------------


class _FakeEntryPoint:
    def __init__(self, name, value, target=None, error=None):
        self.name = name
        self.value = value
        self._target = target
        self._error = error

    def load(self):
        if self._error:
            raise self._error
        return self._target


def _patch_entry_points(monkeypatch, groups):
    """groups: {group_name: [_FakeEntryPoint, ...]}"""

    class _Eps:
        def select(self, group):
            return groups.get(group, [])

    fake_metadata = SimpleNamespace(entry_points=lambda: _Eps())
    monkeypatch.setattr(providers_module, "importlib_metadata", fake_metadata)


@pytest.fixture(autouse=True)
def _no_real_entry_points(monkeypatch):
    _patch_entry_points(monkeypatch, {})


@pytest.fixture
def fake_pkg(monkeypatch):
    module = types.ModuleType("fake_kirak_provider_pkg")
    module.Lazy = type("Lazy", (_Base,), {})
    monkeypatch.setitem(sys.modules, "fake_kirak_provider_pkg", module)
    return module


def _registry(**builtins):
    return ProviderRegistry("storage", _Base, builtins or None)


# ---------------------------------------------------------------------------
# ProviderRegistry
# ---------------------------------------------------------------------------


class TestRegistryRegister:
    def test_register_and_resolve(self):
        registry = _registry()
        registry.register("local", _Local)
        assert registry.resolve("local") is _Local

    def test_type_names_are_case_insensitive(self):
        registry = _registry()
        registry.register("Local", _Local)
        assert registry.resolve(" LOCAL ") is _Local

    def test_decorator_form(self):
        registry = _registry()

        @registry.register("local")
        class Decorated(_Base):
            pass

        assert registry.resolve("local") is Decorated

    def test_duplicate_registration_raises(self):
        registry = _registry()
        registry.register("local", _Local)
        with pytest.raises(ValueError, match="already registered"):
            registry.register("local", _Cloud)

    def test_clash_with_builtin_raises(self):
        registry = _registry(aws=("fake_kirak_provider_pkg:Lazy", None))
        with pytest.raises(ValueError, match="already registered"):
            registry.register("aws", _Local)

    def test_non_subclass_rejected(self):
        registry = _registry()
        with pytest.raises(TypeError, match="must subclass _Base"):
            registry.register("bad", _NotAProvider)

    def test_empty_name_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            _registry().register("  ", _Local)


class TestRegistryBuiltins:
    def test_builtin_resolves_lazily(self, fake_pkg):
        registry = _registry(lazy=("fake_kirak_provider_pkg:Lazy", None))
        assert registry.resolve("lazy") is fake_pkg.Lazy

    def test_has_does_not_import(self):
        registry = _registry(aws=("package_that_does_not_exist_xyz:Cls", "storage"))
        assert registry.has("aws") is True

    def test_missing_dependency_gives_install_hint(self):
        registry = _registry(aws=("package_that_does_not_exist_xyz:Cls", "storage"))
        with pytest.raises(KirakException) as exc_info:
            registry.resolve("aws")
        assert exc_info.value.code == "PROVIDER_IMPORT_ERROR"
        assert "pip install kirak[storage]" in exc_info.value.message

    def test_builtin_must_subclass_base(self, monkeypatch):
        module = types.ModuleType("fake_kirak_bad_pkg")
        module.Bad = _NotAProvider
        monkeypatch.setitem(sys.modules, "fake_kirak_bad_pkg", module)
        registry = _registry(bad=("fake_kirak_bad_pkg:Bad", None))
        with pytest.raises(KirakException) as exc_info:
            registry.resolve("bad")
        assert exc_info.value.code == "PROVIDER_INVALID"

    def test_unknown_type(self):
        with pytest.raises(KirakException) as exc_info:
            _registry().resolve("nope")
        assert exc_info.value.code == "PROVIDER_UNKNOWN_TYPE"
        assert exc_info.value.status_code == 500


class TestRegistryEntryPoints:
    GROUP = "kirak.storage_providers"

    def test_group_name(self):
        assert _registry().entry_point_group == self.GROUP
        assert ProviderRegistry("notifications_email").entry_point_group == (
            "kirak.notifications_email_providers"
        )

    def test_found(self, monkeypatch):
        ep = _FakeEntryPoint("gcs", "pkg:Gcs", target=_Local)
        _patch_entry_points(monkeypatch, {self.GROUP: [ep]})
        registry = _registry()
        assert registry.has("gcs") is True
        assert registry.resolve("gcs") is _Local

    def test_missing(self, monkeypatch):
        _patch_entry_points(monkeypatch, {self.GROUP: [_FakeEntryPoint("gcs", "pkg:Gcs", _Local)]})
        registry = _registry()
        assert registry.has("azure") is False
        with pytest.raises(KirakException) as exc_info:
            registry.resolve("azure")
        assert exc_info.value.code == "PROVIDER_UNKNOWN_TYPE"

    def test_broken_import_names_the_package(self, monkeypatch):
        ep = _FakeEntryPoint("gcs", "kirak_gcs:Gcs", error=ImportError("no module google"))
        _patch_entry_points(monkeypatch, {self.GROUP: [ep]})
        with pytest.raises(KirakException) as exc_info:
            _registry().resolve("gcs")
        assert exc_info.value.code == "PROVIDER_IMPORT_ERROR"
        assert "kirak_gcs:Gcs" in exc_info.value.message

    def test_two_packages_claiming_one_name(self, monkeypatch):
        eps = [
            _FakeEntryPoint("gcs", "pkg_a:Gcs", target=_Local),
            _FakeEntryPoint("gcs", "pkg_b:Gcs", target=_Local),
        ]
        _patch_entry_points(monkeypatch, {self.GROUP: eps})
        with pytest.raises(KirakException) as exc_info:
            _registry().resolve("gcs")
        assert exc_info.value.code == "PROVIDER_INVALID"
        assert "pkg_a:Gcs" in exc_info.value.message and "pkg_b:Gcs" in exc_info.value.message

    def test_entry_point_must_subclass_base(self, monkeypatch):
        ep = _FakeEntryPoint("gcs", "pkg:Gcs", target=_NotAProvider)
        _patch_entry_points(monkeypatch, {self.GROUP: [ep]})
        with pytest.raises(KirakException) as exc_info:
            _registry().resolve("gcs")
        assert exc_info.value.code == "PROVIDER_INVALID"

    def test_builtin_wins_over_entry_point(self, monkeypatch, fake_pkg):
        ep = _FakeEntryPoint("lazy", "pkg:Other", target=_Local)
        _patch_entry_points(monkeypatch, {self.GROUP: [ep]})
        registry = _registry(lazy=("fake_kirak_provider_pkg:Lazy", None))
        assert registry.resolve("lazy") is fake_pkg.Lazy

    def test_registered_wins_over_entry_point(self, monkeypatch):
        ep = _FakeEntryPoint("gcs", "pkg:Gcs", target=_Cloud)
        _patch_entry_points(monkeypatch, {self.GROUP: [ep]})
        registry = _registry()
        registry.register("gcs", _Local)
        assert registry.resolve("gcs") is _Local

    def test_python39_dict_style_entry_points(self, monkeypatch):
        ep = _FakeEntryPoint("gcs", "pkg:Gcs", target=_Local)
        fake_metadata = SimpleNamespace(entry_points=lambda: {self.GROUP: [ep]})
        monkeypatch.setattr(providers_module, "importlib_metadata", fake_metadata)
        assert _registry().resolve("gcs") is _Local


# ---------------------------------------------------------------------------
# ProviderSet
# ---------------------------------------------------------------------------


def _set(providers, default="main", env_prefix="KIRAK_STORAGE", required=True, module=None):
    registry = _registry()
    registry.register("local", _Local)
    registry.register("cloud", _Cloud)
    return ProviderSet(registry, default, providers, module=module,
                       env_prefix=env_prefix, required=required)


TWO = {
    "main": {"type": "cloud", "bucket": "app-assets"},
    "archive": {"type": "cloud", "bucket": "app-archive"},
}


class TestProviderSetSelection:
    def test_default_used_when_no_name(self):
        provider_set = _set(TWO)
        assert provider_set.get().config["bucket"] == "app-assets"

    def test_named_instance_selected(self):
        provider_set = _set(TWO)
        assert provider_set.get("archive").config["bucket"] == "app-archive"

    def test_two_instances_of_one_type_are_distinct(self):
        provider_set = _set(TWO)
        assert provider_set.get("main") is not provider_set.get("archive")

    def test_type_name_is_not_a_valid_selector(self):
        provider_set = _set(TWO)
        with pytest.raises(KirakException) as exc_info:
            provider_set.get("cloud")
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    def test_unlisted_name_rejected_without_the_active_list(self, caplog):
        """The configured names are the app's setup: logged, never told to the caller
        (who may be anonymous, e.g. POST /payments/webhook/<name>)."""
        provider_set = _set(TWO)
        with caplog.at_level("WARNING"), pytest.raises(KirakException) as exc_info:
            provider_set.get("gcs")
        err = exc_info.value
        assert err.code == "PROVIDER_NOT_CONFIGURED"
        assert err.status_code == 400
        assert "active" not in err.details
        assert "main" not in err.message
        assert "main, archive" in caplog.text

    def test_registered_but_unlisted_type_is_not_selectable(self):
        # "local" is registered but not listed in providers: the allow-list wins.
        provider_set = _set(TWO)
        with pytest.raises(KirakException) as exc_info:
            provider_set.get("local")
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    def test_empty_set_rejects_everything(self):
        provider_set = _set({}, default=None, required=False)
        with pytest.raises(KirakException) as exc_info:
            provider_set.get()
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    def test_instances_are_cached(self):
        provider_set = _set(TWO)
        assert provider_set.get("main") is provider_set.get("main")
        assert provider_set.get() is provider_set.get("main")

    def test_import_error_in_provider_init_becomes_provider_import_error(self):
        class NeedsSdk(_Base):
            def __init__(self, config, module=None):
                raise ImportError("No module named 'sdk'")

        registry = _registry()
        registry.register("needs_sdk", NeedsSdk)
        provider_set = ProviderSet(registry, "a", {"a": {"type": "needs_sdk"}})
        with pytest.raises(KirakException) as exc_info:
            provider_set.get()
        assert exc_info.value.code == "PROVIDER_IMPORT_ERROR"
        assert "No module named 'sdk'" in exc_info.value.message

    def test_import_error_hint_uses_the_builtins_extra(self, monkeypatch):
        class NeedsSdk(_Base):
            def __init__(self, config, module=None):
                raise ImportError("No module named 'sdk'")

        module = types.ModuleType("fake_needs_sdk_pkg")
        module.NeedsSdk = NeedsSdk
        monkeypatch.setitem(sys.modules, "fake_needs_sdk_pkg", module)
        registry = _registry(cloud=("fake_needs_sdk_pkg:NeedsSdk", "storage"))
        provider_set = ProviderSet(registry, "a", {"a": {"type": "cloud"}})
        with pytest.raises(KirakException) as exc_info:
            provider_set.get()
        assert "pip install kirak[storage]" in exc_info.value.message

    def test_names_of_type(self):
        provider_set = _set({**TWO, "disk": {"type": "local"}})
        assert provider_set.names_of_type("cloud") == ["main", "archive"]
        assert provider_set.names_of_type(" LOCAL ") == ["disk"]
        assert provider_set.names_of_type("nope") == []

    def test_module_passed_as_second_argument(self):
        module = object()
        assert _set(TWO, module=module).get().module is module

    def test_concurrent_first_access_builds_once(self):
        built = []

        class Slow(_Base):
            def __init__(self, config, module=None):
                built.append(1)
                super().__init__(config, module)

        registry = _registry()
        registry.register("slow", Slow)
        provider_set = ProviderSet(registry, "a", {"a": {"type": "slow"}})
        results = []
        threads = [threading.Thread(target=lambda: results.append(provider_set.get())) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(built) == 1
        assert len({id(r) for r in results}) == 1


class TestProviderSetConfig:
    def test_instance_gets_name_and_type(self):
        config = _set(TWO).get("archive").config
        assert config["name"] == "archive"
        assert config["type"] == "cloud"

    def test_secrets_read_from_instance_scoped_env(self, monkeypatch):
        monkeypatch.setenv("KIRAK_STORAGE_MAIN_ACCESS_KEY", "main-key")
        monkeypatch.setenv("KIRAK_STORAGE_ARCHIVE_ACCESS_KEY", "archive-key")
        provider_set = _set(TWO)
        assert provider_set.get("main").config["access_key"] == "main-key"
        assert provider_set.get("archive").config["access_key"] == "archive-key"

    def test_provider_never_sees_another_providers_secret(self, monkeypatch):
        monkeypatch.setenv("KIRAK_STORAGE_MAIN_SECRET_KEY", "main-secret")
        monkeypatch.setenv("KIRAK_STORAGE_ARCHIVE_SECRET_KEY", "archive-secret")
        provider_set = _set(TWO)
        archive = provider_set.get("archive").config
        assert archive["secret_key"] == "archive-secret"
        assert "main-secret" not in archive.values()

    def test_module_wide_env_var_is_not_used(self, monkeypatch):
        monkeypatch.setenv("KIRAK_STORAGE_SECRET_KEY", "shared")
        assert _set(TWO).get("main").config["secret_key"] is None

    def test_missing_secret_env_is_none(self, monkeypatch):
        monkeypatch.delenv("KIRAK_STORAGE_MAIN_ACCESS_KEY", raising=False)
        assert _set(TWO).get("main").config["access_key"] is None

    def test_secret_in_kirak_json_rejected(self):
        provider_set = _set({"main": {"type": "cloud", "secret_key": "oops"}})
        with pytest.raises(ConfigurationError, match="environment variables"):
            provider_set.get("main")

    def test_config_is_a_copy_of_the_manifest_entry(self):
        providers = {"main": {"type": "local"}}
        _set(providers).get("main").config["extra"] = 1
        assert providers == {"main": {"type": "local"}}


class TestProviderSetValidate:
    def test_valid_set_passes(self):
        _set(TWO).validate()

    def test_empty_required_set_fails(self):
        with pytest.raises(ConfigurationError, match="No storage providers configured"):
            _set({}, default=None).validate()

    def test_empty_optional_set_passes(self):
        _set({}, default=None, required=False).validate()

    def test_missing_default_fails(self):
        with pytest.raises(ConfigurationError, match="default_provider is required"):
            _set(TWO, default=None).validate()

    def test_default_must_be_listed(self):
        with pytest.raises(ConfigurationError, match="'gcs' is not listed"):
            _set(TWO, default="gcs").validate()

    def test_missing_type_fails(self):
        with pytest.raises(ConfigurationError, match="'main' has no type"):
            _set({"main": {"bucket": "x"}}).validate()

    def test_unknown_type_fails(self):
        with pytest.raises(ConfigurationError, match="unknown type 'azure'"):
            _set({"main": {"type": "azure"}}).validate()

    def test_reserved_name_key_fails(self):
        with pytest.raises(ConfigurationError, match="reserved key"):
            _set({"main": {"type": "local", "name": "x"}}).validate()

    def test_validate_does_not_import_or_build(self):
        registry = _registry(aws=("package_that_does_not_exist_xyz:Cls", "storage"))
        ProviderSet(registry, "main", {"main": {"type": "aws"}}).validate()

    def test_custom_type_registered_before_validate_is_accepted(self):
        registry = _registry()
        provider_set = ProviderSet(registry, "main", {"main": {"type": "acme"}})
        with pytest.raises(ConfigurationError):
            provider_set.validate()
        registry.register("acme", _Local)
        provider_set.validate()


# ---------------------------------------------------------------------------
# Manifest shape
# ---------------------------------------------------------------------------


class TestManifestProviderShape:
    def _load(self, tmp_path, data):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(json.dumps(data), encoding="utf-8")
        return load_manifest(tmp_path)

    @pytest.mark.parametrize("section", ["storage", "payments", "scheduler"])
    def test_flat_sections_parse_providers(self, tmp_path, section):
        m = self._load(tmp_path, {section: {
            "default_provider": "main",
            "providers": {"main": {"type": "x", "opt": 1}},
        }})
        parsed = getattr(m, section)
        assert parsed.default_provider == "main"
        assert parsed.providers == {"main": {"type": "x", "opt": 1}}

    def test_notifications_channels_parse(self, tmp_path):
        m = self._load(tmp_path, {"notifications": {
            "email": {"default_provider": "ses", "providers": {"ses": {"type": "aws_ses"}}},
            "sms": {"default_provider": "sns", "providers": {"sns": {"type": "aws_sns"}}},
        }})
        assert m.notifications.email["default_provider"] == "ses"
        assert m.notifications.sms["providers"]["sns"]["type"] == "aws_sns"
        assert m.notifications.push == {}

    def test_defaults_are_empty(self, tmp_path):
        m = self._load(tmp_path, {"version": "1"})
        assert m.storage.providers == {} and m.storage.default_provider is None
        assert m.payments.providers == {}
        assert m.scheduler.providers == {}

    def test_provider_without_type_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="validation failed"):
            self._load(tmp_path, {"storage": {"providers": {"main": {"bucket": "x"}}}})

    def test_bad_instance_name_rejected(self, tmp_path):
        for bad in ("Main", "my-bucket", "1st", ""):
            with pytest.raises(ValueError, match="validation failed"):
                self._load(tmp_path, {"storage": {"providers": {bad: {"type": "x"}}}})

    def test_unknown_notification_channel_key_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="validation failed"):
            self._load(tmp_path, {"notifications": {"email": {"providers_typo": {}}}})


# ---------------------------------------------------------------------------
# Startup wiring
# ---------------------------------------------------------------------------


class TestStartupValidation:
    def _fake_kirak(self, **modules):
        return SimpleNamespace(**modules)

    def test_validates_every_provider_set_of_enabled_modules(self):
        from kirak.kirak_instance import Kirak
        first, second = MagicMock(), MagicMock()
        first.names = ["main"]
        second.names = []
        module = SimpleNamespace(provider_sets=lambda: [first, second], validate_startup=lambda: None)
        Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])
        first.validate.assert_called_once()
        second.validate.assert_called_once()

    def test_builds_every_configured_provider_instance(self):
        from kirak.kirak_instance import Kirak
        ps = MagicMock()
        ps.names = ["main", "backup"]
        module = SimpleNamespace(provider_sets=lambda: [ps], validate_startup=lambda: None)
        Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])
        ps.get.assert_any_call("main")
        ps.get.assert_any_call("backup")
        assert ps.get.call_count == 2

    def test_empty_provider_set_skips_get(self):
        from kirak.kirak_instance import Kirak
        ps = MagicMock()
        ps.names = []
        module = SimpleNamespace(provider_sets=lambda: [ps], validate_startup=lambda: None)
        Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])
        ps.get.assert_not_called()

    def test_configuration_error_from_get_propagates(self):
        from kirak.kirak_instance import Kirak
        ps = MagicMock()
        ps.names = ["main"]
        ps.get.side_effect = ConfigurationError("secret_key must come from environment variables")
        module = SimpleNamespace(provider_sets=lambda: [ps], validate_startup=lambda: None)
        with pytest.raises(ConfigurationError, match="secret_key"):
            Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])

    def test_kirak_exception_from_get_propagates(self):
        from kirak.kirak_instance import Kirak
        ps = MagicMock()
        ps.names = ["main"]
        ps.get.side_effect = KirakException("could not be imported", code="PROVIDER_IMPORT_ERROR")
        module = SimpleNamespace(provider_sets=lambda: [ps], validate_startup=lambda: None)
        with pytest.raises(KirakException, match="could not be imported"):
            Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])

    def test_calls_validate_startup_after_the_provider_sets(self):
        from kirak.kirak_instance import Kirak
        module = SimpleNamespace(provider_sets=lambda: [], validate_startup=MagicMock())
        Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])
        module.validate_startup.assert_called_once()

    def test_configuration_error_propagates(self):
        from kirak.kirak_instance import Kirak
        bad = MagicMock()
        bad.names = []
        bad.validate.side_effect = ConfigurationError("bad providers")
        module = SimpleNamespace(provider_sets=lambda: [bad])
        with pytest.raises(ConfigurationError, match="bad providers"):
            Kirak._validate_module_providers(self._fake_kirak(storage=module), ["storage"])

    def test_module_that_fails_to_load_is_skipped(self):
        from kirak.kirak_instance import Kirak

        class _Broken:
            @property
            def storage(self):
                raise ImportError("extra not installed")

        Kirak._validate_module_providers(_Broken(), ["storage"])

    def test_base_module_default_has_no_provider_sets(self):
        from kirak.core.base_module import BaseModule
        assert BaseModule.provider_sets(MagicMock()) == []

    def test_mount_routers_validates_before_mounting(self):
        from kirak.kirak_instance import Kirak
        calls = []
        fake = MagicMock()
        fake._validate_module_providers.side_effect = lambda names: calls.append(("validate", names))
        fake.app.include_router.side_effect = lambda *a, **k: calls.append(("mount",))
        Kirak.mount_routers(fake, include_crud=False, modules=["payments"])
        validate_index = calls.index(("validate", ["payments"]))
        module_mounts = [i for i, c in enumerate(calls) if c == ("mount",)]
        assert validate_index < module_mounts[-1]
        assert fake.app.include_router.call_count >= 3

    def test_mount_routers_stops_on_provider_config_error(self):
        from kirak.kirak_instance import Kirak
        fake = MagicMock()
        fake._validate_module_providers.side_effect = ConfigurationError("bad")
        with pytest.raises(ConfigurationError):
            Kirak.mount_routers(fake, include_crud=False, modules=["payments"])


# ---------------------------------------------------------------------------
# TimedProviderMixin
# ---------------------------------------------------------------------------

from abc import abstractmethod

import kirak.core.utils.provider_timing as provider_timing_module
import kirak.core.utils.query_timing as query_timing_module
from kirak.core.providers import TimedProviderMixin
from kirak.core.utils.provider_timing import consume_provider_time, reset_provider_time
from kirak.core.utils.query_timing import consume_db_time, record_db_time, reset_db_time
from kirak.middleware.request_context import clear_request_context, set_request_id


class TestTimedProviderMixin:
    @pytest.fixture(autouse=True)
    def _isolated_state(self):
        """Both timing accumulators are module-level singletons, shared
        across the whole pytest session -- clear their stacks so one test's
        leftover frames can't leak into another's."""
        clear_request_context()
        provider_timing_module._provider_time._stacks.clear()
        provider_timing_module._provider_time._started_at.clear()
        query_timing_module._db_time._stacks.clear()
        query_timing_module._db_time._started_at.clear()
        yield
        clear_request_context()
        provider_timing_module._provider_time._stacks.clear()
        provider_timing_module._provider_time._started_at.clear()
        query_timing_module._db_time._stacks.clear()
        query_timing_module._db_time._started_at.clear()

    def _base(self):
        class Base(TimedProviderMixin, ABC):
            @abstractmethod
            async def charge(self, amount): ...

        return Base

    async def test_concrete_async_method_is_wrapped_and_timed(self):
        Base = self._base()

        class Stripe(Base):
            async def charge(self, amount):
                return f"charged {amount}"

        set_request_id("r1")
        reset_provider_time()
        result = await Stripe().charge(10)
        assert result == "charged 10"
        assert consume_provider_time() > 0.0

    def test_sync_methods_and_properties_are_left_alone(self):
        Base = self._base()

        class Stripe(Base):
            async def charge(self, amount):
                return amount

            @property
            def instance_name(self):
                return "main"

            def is_push_based(self):
                return False

        # Not wrapped -- neither is a coroutine function.
        assert not hasattr(Stripe.instance_name.fget, "__wrapped__")
        assert not hasattr(Stripe.is_push_based, "__wrapped__")

    def test_private_methods_are_left_alone(self):
        Base = self._base()

        class Stripe(Base):
            async def charge(self, amount):
                return await self._do_charge(amount)

            async def _do_charge(self, amount):
                return amount

        assert not hasattr(Stripe._do_charge, "__wrapped__")
        assert hasattr(Stripe.charge, "__wrapped__")

    def test_abstract_method_placeholder_on_base_is_not_wrapped(self):
        """The ABC's own abstractmethod is a placeholder, not a real call
        site -- wrapping it would be harmless but pointless, and matters for
        __abstractmethods__ tracking (see next test)."""
        Base = self._base()
        assert not hasattr(Base.charge, "__wrapped__")

    def test_base_class_remains_correctly_abstract(self):
        """Regression coverage: __init_subclass__ mutating vars(cls) must not
        interfere with ABCMeta's __abstractmethods__ computation."""
        Base = self._base()
        assert "charge" in Base.__abstractmethods__
        with pytest.raises(TypeError):
            Base()

    def test_isinstance_against_capability_mixin_is_unaffected(self):
        """Payments' operations isinstance()-check providers against
        capability mixins (SupportsSubscriptionLifecycle etc.) -- wrapping
        must not break that, since it mutates the real class, not a proxy."""

        class SupportsPause(ABC):
            @abstractmethod
            async def pause(self): ...

        Base = self._base()

        class Stripe(Base, SupportsPause):
            async def charge(self, amount):
                return amount

            async def pause(self):
                return None

        stripe = Stripe()
        assert isinstance(stripe, SupportsPause)
        assert isinstance(stripe, Base)

    async def test_nested_db_time_is_excluded_from_provider_time(self, monkeypatch):
        """A provider method that writes through the CRUD engine must not have
        that DB time counted again in provider_duration_ms."""
        Base = self._base()
        clock = SimpleNamespace(now=0.0)
        monkeypatch.setattr(providers_module, "time", SimpleNamespace(perf_counter=lambda: clock.now))

        class Stripe(Base):
            async def charge(self, amount):
                clock.now += 0.05  # 50 ms in the call
                record_db_time(20.0)  # of which 20 ms is a nested _kirak_update
                return amount

        set_request_id("r1")
        reset_db_time()
        reset_provider_time()

        await Stripe().charge(10)

        assert consume_db_time() == 20.0
        assert consume_provider_time() == pytest.approx(30.0)
