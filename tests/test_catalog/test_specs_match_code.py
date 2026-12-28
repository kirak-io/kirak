# SPDX-License-Identifier: Apache-2.0
"""Drift guards: every spec in kirak/catalog/specs must agree with the code it describes.

A new module, provider, operation, setting or secret that is added to the code but not to
its spec (or the other way round) fails here, so the catalog -- and everything that reads
it -- cannot fall behind.
"""
import ast
import importlib
import importlib.metadata
import inspect
import json
import re
from pathlib import Path

import pytest

from kirak.catalog import specs
from kirak.catalog.types import ProviderKindSpec, ProviderSpec

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "kirak"
SPECS_DIR = PACKAGE_DIR / "catalog" / "specs"

ALL_PROVIDERS = [
    pytest.param(module, kind, spec, id=f"{module.name}.{kind.name or '-'}.{spec.type}")
    for module in specs.MODULES
    for kind in module.provider_kinds
    for spec in kind.providers
]


def _load(class_path):
    module_path, _, class_name = class_path.partition(":")
    try:
        return getattr(importlib.import_module(module_path), class_name)
    except ImportError as exc:
        pytest.skip(f"optional dependency not installed: {exc}")


# Keys a provider reads from its config: config.get("x"), config["x"], _int_setting("x"),
# _require("x", "y"). "name" and "type" are added by the framework.
_READ_PATTERNS = (
    re.compile(r"config(?:\.get\(|\[)\s*['\"]([a-z_]+)['\"]"),
    re.compile(r"_int_setting\(\s*['\"]([a-z_]+)['\"]"),
)
_REQUIRE_CALL = re.compile(r"_require\(([^)]*)\)")
_QUOTED = re.compile(r"['\"]([a-z_]+)['\"]")
_FRAMEWORK_KEYS = {"name", "type"}


def _config_keys_read(cls):
    keys = set()
    for klass in cls.__mro__:
        if not klass.__module__.startswith("kirak."):
            continue
        source = inspect.getsource(klass)
        for pattern in _READ_PATTERNS:
            keys |= set(pattern.findall(source))
        for args in _REQUIRE_CALL.findall(source):
            keys |= set(_QUOTED.findall(args))
    return keys - _FRAMEWORK_KEYS


class TestProviderSpecs:
    @pytest.mark.parametrize("module,kind,spec", ALL_PROVIDERS)
    def test_class_matches_spec(self, module, kind: ProviderKindSpec, spec: ProviderSpec):
        cls = _load(spec.class_path)
        assert spec.type == cls.TYPE_NAME
        assert tuple(getattr(cls, "SECRET_FIELDS", ())) == spec.secret_fields
        capabilities = sorted(k.__name__ for k in cls.__mro__ if k.__name__.startswith("Supports"))
        assert capabilities == sorted(spec.capabilities)

    @pytest.mark.parametrize("module,kind,spec", ALL_PROVIDERS)
    def test_spec_declares_every_config_key_the_class_reads(self, module, kind, spec):
        declared = {s.name for s in spec.settings} | set(spec.secret_fields)
        assert _config_keys_read(_load(spec.class_path)) == declared

    @pytest.mark.parametrize("module,kind,spec", ALL_PROVIDERS)
    def test_every_description_is_written(self, module, kind, spec):
        assert spec.summary
        assert all(s.description for s in spec.settings + spec.secrets)

    @pytest.mark.parametrize("module,kind,spec", ALL_PROVIDERS)
    def test_pip_extra_exists_and_installs_the_checked_package(self, module, kind, spec):
        if spec.pip_extra is None:
            return
        assert spec.pip_extra in importlib.metadata.metadata("kirak").get_all("Provides-Extra")
        if spec.install_check is None:
            return  # the provider needs no package of its own (the AWS ones: kirak/core/aws.py)
        try:
            installed = importlib.util.find_spec(spec.install_check) is not None
        except ModuleNotFoundError:
            installed = False
        if not installed:
            pytest.skip(f"optional dependency not installed: {spec.install_check}")


_CHECK_EXEMPT = {
    # Needs the app's database pool to be built and has no credentials of its own: callers
    # check the database itself.
    ("scheduler", "database"),
}


def _checked_providers():
    return [p for p in ALL_PROVIDERS if (p.values[0].name, p.values[2].type) not in _CHECK_EXEMPT]


class TestCredentialChecks:
    @pytest.mark.parametrize("module,kind,spec", _checked_providers())
    def test_every_builtin_provider_has_a_check(self, module, kind, spec):
        from kirak.core.provider_check import ProviderCheckMixin
        cls = _load(spec.class_path)
        assert cls._check_live is not ProviderCheckMixin._check_live, "implement _check_live()"
        assert spec.verifies, "describe the live check in ProviderSpec.verifies"

    def test_exempt_providers_exist(self):
        """Guards the exemption list, which would otherwise outlive a removed provider."""
        declared = {(m.name, s.type) for m, _, s in (p.values for p in ALL_PROVIDERS)}
        assert _CHECK_EXEMPT <= declared


class TestRegistriesAndEnvPrefixes:
    def _registries(self):
        from kirak.integrations.providers.registry import create_integrations_registry
        from kirak.notifications.providers.registry import create_notification_registries
        from kirak.payments.providers.registry import create_payments_registry
        from kirak.scheduler.backends.registry import create_scheduler_registry
        from kirak.storage.providers.registry import create_storage_registry
        from kirak.vector.providers.registry import create_vector_registries
        registries = {
            ("integrations", ""): create_integrations_registry(),
            ("payments", ""): create_payments_registry(),
            ("scheduler", ""): create_scheduler_registry(),
            ("storage", ""): create_storage_registry(),
        }
        registries.update({("notifications", k): r for k, r in create_notification_registries().items()})
        registries.update({("vector", k): r for k, r in create_vector_registries().items()})
        return registries

    def test_every_provider_kind_has_the_registry_the_module_builds(self):
        registries = self._registries()
        declared = {(m.name, k.name): k for m in specs.MODULES for k in m.provider_kinds}
        assert set(declared) == set(registries)
        for key, kind in declared.items():
            assert registries[key].kind == kind.registry_kind, key
            assert registries[key].entry_point_group == kind.entry_point_group, key

    def test_env_prefixes_match_the_modules(self):
        from kirak.integrations import integrations
        from kirak.notifications import notifications
        from kirak.payments import payments
        from kirak.scheduler import scheduler
        from kirak.storage import storage
        from kirak.vector import vector
        prefixes = {
            "integrations": integrations.ENV_PREFIX, "notifications": notifications.ENV_PREFIX,
            "payments": payments.ENV_PREFIX,
            "scheduler": scheduler.ENV_PREFIX, "storage": storage.ENV_PREFIX, "vector": vector.ENV_PREFIX,
        }
        for module in specs.MODULES:
            for kind in module.provider_kinds:
                expected = prefixes[module.name] + (f"_{kind.name.upper()}" if kind.name else "")
                assert kind.env_prefix == expected, (module.name, kind.name)


class TestModuleSpecs:
    def _instances(self):
        from kirak.ai import AI
        from kirak.auth import Auth
        from kirak.monitoring import Monitoring
        from kirak.notifications import Notifications
        from kirak.payments import Payments
        from kirak.scheduler import Scheduler
        from kirak.storage import Storage
        from kirak.vector import Vector
        return {
            "ai": AI(), "auth": Auth(), "monitoring": Monitoring(), "notifications": Notifications(),
            "payments": Payments(), "scheduler": Scheduler(), "storage": Storage(), "vector": Vector(),
        }

    def test_every_registered_module_has_a_spec(self):
        import importlib.util
        from kirak.kirak_instance import Kirak

        def _sdk_installed(m):
            if not m.install_check:
                return True
            try:
                return importlib.util.find_spec(m.install_check) is not None
            except (ModuleNotFoundError, ValueError):
                return False

        optional = {m.name for m in specs.MODULES if not m.always_enabled and _sdk_installed(m)}
        Kirak.load_builtin_modules()  # an app does this when it starts
        assert set(Kirak._module_registry) == optional

    def test_operations_and_hook_model_match_the_module(self, monkeypatch):
        from cryptography.fernet import Fernet
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        for name, instance in self._instances().items():
            spec = specs.MODULES_BY_NAME[name]
            assert sorted(op.lstrip("_") for op in instance.operations) == sorted(op.name for op in spec.operations), name
            assert getattr(instance, "_default_model", None) == spec.hook_model, name

    def test_crud_operations_match_the_engine(self):
        from kirak.catalog.specs import core
        from kirak.core.engine import CrudEngine
        engine_ops = {op.lstrip("_") for op in CrudEngine().operations}
        assert engine_ops == set(core.CRUD_OPERATIONS) | {core.GRAPHQL_OPERATION}

    def test_bundled_models_files_exist(self):
        for module in specs.MODULES:
            if module.models_file:
                assert json.loads((PACKAGE_DIR / module.models_file).read_text(encoding="utf-8")), module.name

    def test_manifest_sections_exist(self):
        from kirak import schemas
        sections = schemas.load_schema("manifest")["properties"]
        for module in specs.MODULES:
            if module.manifest_section is None:  # mcp: servers live in mcp/*.json, not kirak.json
                continue
            assert module.manifest_section in sections, module.name

    def test_ai_model_providers_install_their_sdk(self):
        from kirak.catalog.specs.ai import MODEL_PROVIDERS
        checked = 0
        for provider in MODEL_PROVIDERS:
            if importlib.util.find_spec(provider.install_check) is None:
                continue
            assert importlib.util.find_spec(provider.install_check) is not None, provider.name
            checked += 1
        if not checked:
            pytest.skip("no AI model provider SDKs installed")

    def test_pydantic_ai_accepts_the_installed_sdks(self):
        """The SDK being importable is not enough: pydantic-ai refuses an SDK version it does
        not support (openai 1.x with pydantic-ai 2.49), which only importing its model shows."""
        from kirak.catalog.specs.ai import MODEL_PROVIDERS
        checked = 0
        for provider in MODEL_PROVIDERS:
            if importlib.util.find_spec(provider.install_check) is None:
                continue
            importlib.import_module(f"pydantic_ai.models.{provider.name}")
            checked += 1
        if not checked:
            pytest.skip("no AI model provider SDKs installed")


_RAISED_CODE = re.compile(r"""\bcode\s*=\s*["']([A-Z][A-Z_]+)["']""")
# Server misconfiguration: a caller cannot act on it, so no spec lists it.
_UNLISTED_CODES = {"CONFIGURATION_ERROR", "PROVIDER_IMPORT_ERROR", "PROVIDER_INVALID",
                   "PROVIDER_NOT_CONFIGURED", "PROVIDER_UNKNOWN_TYPE"}


def _codes_raised_in(*paths):
    files = [f for p in paths for f in ([p] if p.is_file() else p.rglob("*.py"))]
    return {code for f in files for code in _RAISED_CODE.findall(f.read_text(encoding="utf-8"))}


class TestErrorCodes:
    """CORE_ERROR_CODES and ModuleSpec.error_codes are what GET /docs tells callers to branch on."""

    def _listed(self, *specs_):
        from kirak.catalog.specs.core import CORE_ERROR_CODES
        return {e.code for e in CORE_ERROR_CODES} | {e.code for m in specs_ for e in m.error_codes}

    def test_every_listed_code_is_used(self):
        source = "\n".join(p.read_text(encoding="utf-8") for p in PACKAGE_DIR.rglob("*.py")
                           if "catalog" not in p.parts)
        for code in self._listed(*specs.MODULES):
            assert f'"{code}"' in source, code

    def test_core_raises_only_listed_codes(self):
        raised = _codes_raised_in(PACKAGE_DIR / "core", PACKAGE_DIR / "kirak_instance.py")
        assert raised - self._listed(specs.MODULES_BY_NAME["auth"]) - _UNLISTED_CODES == set()

    @pytest.mark.parametrize("module", [m for m in specs.MODULES if m.error_codes], ids=lambda m: m.name)
    def test_a_module_that_lists_codes_lists_all_it_raises(self, module):
        # auth codes are allowed everywhere: other modules authenticate through it
        listed = self._listed(module, specs.MODULES_BY_NAME["auth"])
        assert _codes_raised_in(PACKAGE_DIR / module.name) - listed - _UNLISTED_CODES == set()

    def test_codes_are_unique(self):
        from kirak.catalog.specs.core import CORE_ERROR_CODES
        codes = [e.code for e in CORE_ERROR_CODES] + [e.code for m in specs.MODULES for e in m.error_codes]
        assert len(codes) == len(set(codes))


class TestSpecsStayImportLight:
    """A spec must import when its module's extra is missing: only kirak.catalog.types
    and the standard library."""

    ALLOWED = {"kirak.catalog.types", "typing", "__future__", "kirak.catalog.specs"}

    def test_spec_files_are_found(self):
        """Guards the parametrized test below, which would otherwise pass by checking nothing."""
        assert {p.stem for p in SPECS_DIR.glob("*.py")} >= {"__init__", "auth", "payments", "vector"}

    @pytest.mark.parametrize("path", sorted(SPECS_DIR.glob("*.py")), ids=lambda p: p.name)
    def test_imports(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                target = node.module or ""
                assert node.level > 0 or target in self.ALLOWED, f"{path.name} imports {target}"
            elif isinstance(node, ast.Import):
                names = {alias.name for alias in node.names}
                assert names <= self.ALLOWED, f"{path.name} imports {names}"

    def test_catalog_package_init_imports_nothing_heavy(self):
        tree = ast.parse((PACKAGE_DIR / "catalog" / "__init__.py").read_text(encoding="utf-8"))
        top_level = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        assert all(isinstance(n, ast.ImportFrom) and n.module == "typing" for n in top_level)
