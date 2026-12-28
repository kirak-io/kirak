# SPDX-License-Identifier: Apache-2.0
"""Tests for provider_problems / assert_provider_conforms, and conformance of every built-in provider."""

from abc import ABC, abstractmethod

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.providers import assert_provider_conforms, provider_problems


class _Base(ABC):
    TYPE_NAME = ""
    SECRET_FIELDS = ()

    def __init__(self, config, module=None):
        self.config = config
        self.module = module

    @abstractmethod
    async def send(self): ...


class _Good(_Base):
    TYPE_NAME = "good_one"
    SECRET_FIELDS = ("api_key",)

    async def send(self):
        return None


class TestProviderProblems:
    def test_a_conforming_class_has_no_problems(self):
        assert provider_problems(_Good, _Base) == []
        assert_provider_conforms(_Good, _Base)

    def test_must_subclass_the_base_class(self):
        class Other:
            pass

        assert provider_problems(Other, _Base) == ["must subclass _Base"]

    def test_an_instance_is_not_a_class(self):
        assert provider_problems(_Good({}), _Base) == ["must subclass _Base"]

    def test_abstract_methods_must_be_implemented(self):
        class Partial(_Base):
            TYPE_NAME = "partial"

        assert any("send" in p for p in provider_problems(Partial, _Base))

    @pytest.mark.parametrize("bad", ["", "Has-Caps", "1starts_digit", "has space", None, 3])
    def test_type_name_must_be_valid(self, bad):
        class Bad(_Good):
            TYPE_NAME = bad

        assert any("TYPE_NAME" in p for p in provider_problems(Bad, _Base))

    def test_forgetting_type_name_is_reported(self):
        class Forgot(_Base):
            async def send(self):
                return None

        assert any("TYPE_NAME" in p for p in provider_problems(Forgot, _Base))

    def test_secret_fields_must_be_strings(self):
        class Bad(_Good):
            SECRET_FIELDS = ("ok", 3)

        assert any("SECRET_FIELDS" in p for p in provider_problems(Bad, _Base))

    def test_secret_fields_must_be_a_tuple_not_a_string(self):
        class Bad(_Good):
            SECRET_FIELDS = "api_key"

        assert any("SECRET_FIELDS" in p for p in provider_problems(Bad, _Base))

    def test_secret_fields_cannot_use_reserved_names(self):
        class Bad(_Good):
            SECRET_FIELDS = ("name",)

        assert any("reserved" in p for p in provider_problems(Bad, _Base))

    def test_constructor_must_take_config_and_module(self):
        class OneArg(_Good):
            def __init__(self, config):
                self.config = config

        assert any("__init__" in p for p in provider_problems(OneArg, _Base))

    def test_constructor_module_may_be_positional_or_named_anything(self):
        class Named(_Good):
            def __init__(self, config, payments=None):
                self.config = config

        assert provider_problems(Named, _Base) == []

    def test_event_map_must_be_str_to_str(self):
        class Bad(_Good):
            EVENT_MAP = {"evt": 3}

        assert any("EVENT_MAP" in p for p in provider_problems(Bad, _Base))

    def test_a_valid_event_map_is_accepted(self):
        class WithMap(_Good):
            EVENT_MAP = {"evt": "after_payment_completed"}

        assert provider_problems(WithMap, _Base) == []

    def test_every_problem_is_reported_at_once(self):
        class Many(_Base):
            SECRET_FIELDS = ("name",)

            def __init__(self):
                pass

        assert len(provider_problems(Many, _Base)) >= 4

    def test_assert_lists_the_class_and_problems(self):
        class Bad(_Good):
            TYPE_NAME = "Bad-Name"

        with pytest.raises(AssertionError) as exc_info:
            assert_provider_conforms(Bad, _Base)
        message = str(exc_info.value)
        assert message.startswith("Bad does not conform:")
        assert "TYPE_NAME" in message


def _builtin_cases():
    from kirak.notifications.providers.registry import create_notification_registries
    from kirak.payments.providers.base import PaymentProvider
    from kirak.payments.providers.registry import create_payments_registry
    from kirak.scheduler.backends.base import QueueBackend
    from kirak.scheduler.backends.registry import create_scheduler_registry
    from kirak.storage.providers.base import StorageProvider
    from kirak.storage.providers.registry import create_storage_registry

    notifications = create_notification_registries()
    registries = {
        "payments": (create_payments_registry(), PaymentProvider),
        "storage": (create_storage_registry(), StorageProvider),
        "scheduler": (create_scheduler_registry(), QueueBackend),
    }
    from kirak.notifications.providers import base as notification_base
    registries["email"] = (notifications["email"], notification_base.EmailProvider)
    registries["sms"] = (notifications["sms"], notification_base.SMSProvider)
    registries["push"] = (notifications["push"], notification_base.PushProvider)
    registries["im"] = (notifications["im"], notification_base.IMProvider)
    registries["webhook"] = (notifications["webhook"], notification_base.WebhookProvider)

    cases = []
    for module, (registry, base_class) in registries.items():
        for type_name in registry._builtins:
            cases.append((module, type_name, registry, base_class))
    return cases


@pytest.mark.parametrize(
    "module,type_name,registry,base_class",
    _builtin_cases(),
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_every_builtin_provider_conforms(module, type_name, registry, base_class):
    try:
        cls = registry.resolve(type_name)
    except KirakException as exc:
        if exc.code == "PROVIDER_IMPORT_ERROR":
            pytest.skip(f"optional dependency for {module}/{type_name} is not installed")
        raise
    assert cls.TYPE_NAME == type_name, "TYPE_NAME must equal the registry key"
    assert_provider_conforms(cls, base_class)
