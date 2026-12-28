# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Provider registry and provider sets shared by every module with swappable backends.

    kirak.json                      ProviderRegistry              ProviderSet
    "providers": {                  type name -> class            instance name -> instance
      "main": {"type": "aws"} ---->  built-ins (lazy path)   ---->  default + per-call choice
    }                                register_provider()           lazy, cached, allow-listed
                                     entry points

The registry answers "which class implements this type". The set answers "which
configured instance should serve this call". Only instances listed in kirak.json
can be selected, including from a request payload.
"""

import functools
import importlib
import inspect
import logging
import os
import re
import threading
import time
from importlib import metadata as importlib_metadata
from typing import Any, Callable, Dict, List, Optional, Tuple

from .exceptions import ConfigurationError, KirakException
from .utils.provider_timing import time_provider_call
from .utils.query_timing import peek_db_time

logger = logging.getLogger("kirak.providers")

ENTRY_POINT_GROUP = "kirak.{kind}_providers"

# Keys the framework adds to every provider config; users cannot set them.
RESERVED_CONFIG_KEYS = frozenset({"name", "type"})

# A provider type name is used in kirak.json and as an entry point name.
TYPE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

# Built-in table entry: type name -> ("package.module:ClassName", pip extra or None)
BuiltinTable = Dict[str, Tuple[str, Optional[str]]]


def _normalize_type(type_name: str) -> str:
    return str(type_name).strip().lower()


class ProviderRegistry:
    """Maps provider type names to classes for one module (or one channel)."""

    def __init__(
        self,
        kind: str,
        base_class: Optional[type] = None,
        builtins: Optional[BuiltinTable] = None,
    ) -> None:
        self.kind = kind
        self._base_class = base_class
        self._builtins: BuiltinTable = {_normalize_type(k): v for k, v in (builtins or {}).items()}
        self._registered: Dict[str, type] = {}

    @property
    def entry_point_group(self) -> str:
        return ENTRY_POINT_GROUP.format(kind=self.kind)

    def register(self, type_name: str, cls: Optional[type] = None) -> Any:
        """
        Register a provider class under a type name. Returns cls, or a decorator
        when cls is omitted.

        Raises:
            ValueError: name already used by a built-in or an earlier registration.
            TypeError: cls does not subclass the module's provider base class.
        """
        if cls is None:
            def decorator(target: type) -> type:
                self.register(type_name, target)
                return target
            return decorator

        name = _normalize_type(type_name)
        if not name:
            raise ValueError("Provider type name must not be empty")
        if name in self._builtins or name in self._registered:
            raise ValueError(f"{self.kind} provider type '{name}' is already registered")
        if not self._is_valid(cls):
            raise TypeError(
                f"{self.kind} provider '{name}' must subclass {self._base_class.__name__}"
            )
        self._registered[name] = cls
        return cls

    def has(self, type_name: str) -> bool:
        """True if the type is known. Never imports provider code."""
        name = _normalize_type(type_name)
        if name in self._registered or name in self._builtins:
            return True
        return any(ep.name == name for ep in self._entry_points())

    def resolve(self, type_name: str) -> type:
        """
        Return the class for a type name.

        Order: register_provider(), built-ins, entry points. Built-in and
        entry-point code is imported only here, on first use.

        Raises:
            KirakException: PROVIDER_UNKNOWN_TYPE, PROVIDER_IMPORT_ERROR or PROVIDER_INVALID.
        """
        name = _normalize_type(type_name)
        if name in self._registered:
            return self._registered[name]
        if name in self._builtins:
            return self._load_builtin(name)
        return self._load_entry_point(name)

    def install_hint(self, type_name: str) -> str:
        """Text pointing at the pip extra of a built-in type, or an empty string."""
        entry = self._builtins.get(_normalize_type(type_name))
        if entry is None or entry[1] is None:
            return ""
        return f" Install with: pip install kirak[{entry[1]}]"

    def _is_valid(self, cls: Any) -> bool:
        if self._base_class is None:
            return True
        return isinstance(cls, type) and issubclass(cls, self._base_class)

    def _load_builtin(self, name: str) -> type:
        target, _ = self._builtins[name]
        module_path, _, class_name = target.partition(":")
        try:
            cls = getattr(importlib.import_module(module_path), class_name)
        except ImportError as exc:
            raise KirakException(
                f"{self.kind} provider '{name}' could not be imported: {exc}.{self.install_hint(name)}",
                code="PROVIDER_IMPORT_ERROR",
                status_code=500,
            ) from exc
        self._verify_loaded(name, cls)
        return cls

    def _load_entry_point(self, name: str) -> type:
        matches = [ep for ep in self._entry_points() if ep.name == name]
        if not matches:
            raise KirakException(
                f"Unknown {self.kind} provider type '{name}'",
                code="PROVIDER_UNKNOWN_TYPE",
                status_code=500,
                details={"type": name},
            )
        if len(matches) > 1:
            packages = ", ".join(sorted(ep.value for ep in matches))
            raise KirakException(
                f"{self.kind} provider type '{name}' is claimed by several packages: {packages}",
                code="PROVIDER_INVALID",
                status_code=500,
            )
        try:
            cls = matches[0].load()
        except Exception as exc:
            raise KirakException(
                f"{self.kind} provider '{name}' failed to load from entry point "
                f"'{matches[0].value}': {exc}",
                code="PROVIDER_IMPORT_ERROR",
                status_code=500,
            ) from exc
        self._verify_loaded(name, cls)
        return cls

    def _verify_loaded(self, name: str, cls: Any) -> None:
        if self._is_valid(cls):
            return
        raise KirakException(
            f"{self.kind} provider '{name}' must subclass {self._base_class.__name__}",
            code="PROVIDER_INVALID",
            status_code=500,
        )

    def _entry_points(self) -> List[Any]:
        group = self.entry_point_group
        eps = importlib_metadata.entry_points()
        if hasattr(eps, "select"):
            return list(eps.select(group=group))
        return list(eps.get(group, []))  # Python 3.9 returns a dict


class ProviderSet:
    """
    The configured provider instances of one module (or one channel).

    Args:
        registry: resolves a provider type name to a class.
        default_provider: instance name used when a call passes no provider.
        providers: kirak.json "providers" map, {instance_name: {"type": ..., ...}}.
        module: the owning module instance, passed to each provider as its
            second constructor argument.
        env_prefix: prefix for secret env vars, e.g. "KIRAK_STORAGE". A provider
            class lists its secret fields in SECRET_FIELDS; the value of field F on
            instance "main" is read from <env_prefix>_MAIN_F, upper-cased.
        required: when False an empty set is valid (optional channels such as push).
        checks: extra module-specific validations, each called with this set at the
            end of validate() and expected to raise ConfigurationError.
        config_section: where the set lives in kirak.json (e.g. "vector.embedding"), named
            in the error when a call needs a provider and an optional set is empty.
        has_default: False for a set whose calls always name their instance (integrations):
            it has no default_provider, and a call without a name is refused.
    """

    def __init__(
        self,
        registry: ProviderRegistry,
        default_provider: Optional[str],
        providers: Optional[Dict[str, Dict[str, Any]]],
        module: Any = None,
        env_prefix: str = "KIRAK",
        required: bool = True,
        checks: Optional[List[Callable[["ProviderSet"], None]]] = None,
        config_section: Optional[str] = None,
        has_default: bool = True,
    ) -> None:
        self.registry = registry
        self.default = default_provider
        self._configs: Dict[str, Dict[str, Any]] = dict(providers or {})
        self._module = module
        self._env_prefix = env_prefix
        self._required = required
        self._checks = list(checks or [])
        self._config_section = config_section
        self._has_default = has_default
        self._instances: Dict[str, Any] = {}
        self._lock = threading.Lock()

    @property
    def names(self) -> List[str]:
        return list(self._configs)

    def created(self) -> List[Any]:
        """The instances built so far (instances are built on first use), e.g. to close them."""
        return list(self._instances.values())

    def names_of_type(self, type_name: str) -> List[str]:
        """Instance names whose configured type is type_name, in kirak.json order."""
        wanted = _normalize_type(type_name)
        return [
            name for name, cfg in self._configs.items()
            if _normalize_type(cfg.get("type", "")) == wanted
        ]

    def validate(self) -> None:
        """
        Check the kirak.json shape without importing provider code.

        Raises:
            ConfigurationError: empty required set, missing or unlisted default,
                missing or unknown type, or a reserved key used in provider config.
        """
        where = f"{self.registry.kind} providers"
        if not self._configs:
            if self._required:
                raise ConfigurationError(f"No {where} configured in kirak.json", config_key="providers")
            return
        if not self._has_default:
            pass  # calls name their instance
        elif not self.default:
            raise ConfigurationError(f"{where}: default_provider is required", config_key="default_provider")
        elif self.default not in self._configs:
            raise ConfigurationError(
                f"{where}: default_provider '{self.default}' is not listed in providers "
                f"({', '.join(self.names)})",
                config_key="default_provider",
            )
        for name, cfg in self._configs.items():
            self._validate_entry(where, name, cfg)
        for check in self._checks:
            check(self)

    def _validate_entry(self, where: str, name: str, cfg: Dict[str, Any]) -> None:
        type_name = cfg.get("type")
        if not type_name:
            raise ConfigurationError(f"{where}: provider '{name}' has no type", config_key=f"providers.{name}")
        reserved = RESERVED_CONFIG_KEYS - {"type"}
        clash = reserved.intersection(cfg)
        if clash:
            raise ConfigurationError(
                f"{where}: provider '{name}' uses reserved key(s): {', '.join(sorted(clash))}",
                config_key=f"providers.{name}",
            )
        if not self.registry.has(type_name):
            raise ConfigurationError(
                f"{where}: provider '{name}' has unknown type '{type_name}'",
                config_key=f"providers.{name}.type",
            )

    def get(self, name: Optional[str] = None) -> Any:
        """
        Return the instance for a name, or the default when name is None.
        Instances are created lazily, once, and cached.

        Raises:
            KirakException: PROVIDER_NOT_CONFIGURED (400) for an unlisted name;
                PROVIDER_* (500) if the class cannot be loaded or built.
        """
        chosen = name if name is not None else self.default
        if chosen is None and not self._has_default:
            raise KirakException(
                f"Name the {self.registry.kind} instance to use: there is no default",
                code="PROVIDER_NOT_CONFIGURED",
                status_code=400,
            )
        if chosen is None:
            # Only an optional, empty set has no default (validate() requires one otherwise).
            where = f" ({self._config_section} in kirak.json)" if self._config_section else " in kirak.json"
            raise KirakException(
                f"No {self.registry.kind} provider is configured{where}",
                code="PROVIDER_NOT_CONFIGURED",
                status_code=400,
            )
        if chosen not in self._configs:
            # The configured names go to the log only: the caller may be anyone (an
            # anonymous webhook path names a provider), and the list is the app's setup.
            logger.warning(
                "%s provider '%s' is not configured. Active providers: %s",
                self.registry.kind, chosen, ", ".join(self.names) or "none",
            )
            raise KirakException(
                f"{self.registry.kind} provider '{chosen}' is not configured",
                code="PROVIDER_NOT_CONFIGURED",
                status_code=400,
                details={"provider": chosen},
            )
        instance = self._instances.get(chosen)
        if instance is not None:
            return instance
        with self._lock:
            instance = self._instances.get(chosen)
            if instance is None:
                instance = self._build(chosen)
                self._instances[chosen] = instance
        return instance

    def _build(self, name: str) -> Any:
        cfg = self._configs[name]
        cls = self.registry.resolve(cfg["type"])
        config = self._instance_config(name, cfg, cls)
        logger.debug("Creating %s provider '%s' (type=%s)", self.registry.kind, name, cfg["type"])
        try:
            return cls(config, self._module)
        except ImportError as exc:
            # A provider may import its SDK in __init__ instead of at module level.
            raise KirakException(
                f"{self.registry.kind} provider '{name}' could not be imported: {exc}."
                f"{self.registry.install_hint(cfg['type'])}",
                code="PROVIDER_IMPORT_ERROR",
                status_code=500,
            ) from exc

    def _instance_config(self, name: str, cfg: Dict[str, Any], cls: type) -> Dict[str, Any]:
        secret_fields = tuple(getattr(cls, "SECRET_FIELDS", ()))
        inline = [f for f in secret_fields if f in cfg]
        if inline:
            raise ConfigurationError(
                f"{self.registry.kind} provider '{name}': secret field(s) {', '.join(inline)} "
                f"must come from environment variables, not kirak.json",
                config_key=f"providers.{name}",
            )
        config = dict(cfg)
        for field in secret_fields:
            config[field] = os.getenv(self._env_var(name, field))
        config["name"] = name
        return config

    def _env_var(self, name: str, field: str) -> str:
        return f"{self._env_prefix}_{name}_{field}".upper()


def provider_problems(cls: Any, base_class: type) -> List[str]:
    """
    Static checks a provider class must pass to be registered (empty list = conforms).

    Does not instantiate the class or import its SDK, so it is safe to run in any
    test environment. Checks: subclasses base_class, is not abstract, declares a
    valid TYPE_NAME and SECRET_FIELDS, takes (config, module) in its constructor,
    and (when present) has an EVENT_MAP of str -> str.
    """
    if not (isinstance(cls, type) and issubclass(cls, base_class)):
        return [f"must subclass {base_class.__name__}"]

    problems: List[str] = []
    missing = sorted(getattr(cls, "__abstractmethods__", ()))
    if missing:
        problems.append(f"abstract methods not implemented: {', '.join(missing)}")

    type_name = getattr(cls, "TYPE_NAME", "")
    if not isinstance(type_name, str) or not TYPE_NAME_PATTERN.match(type_name):
        problems.append(
            f"TYPE_NAME must be lowercase letters, digits and '_', starting with a letter (got {type_name!r})"
        )

    secret_fields = getattr(cls, "SECRET_FIELDS", ())
    if not isinstance(secret_fields, (tuple, list)) or not all(isinstance(f, str) and f for f in secret_fields):
        problems.append("SECRET_FIELDS must be a tuple of non-empty strings")
    else:
        clash = RESERVED_CONFIG_KEYS.intersection(secret_fields)
        if clash:
            problems.append(f"SECRET_FIELDS uses reserved name(s): {', '.join(sorted(clash))}")

    try:
        inspect.signature(cls.__init__).bind(None, {}, None)
    except TypeError:
        problems.append("__init__ must accept (config, module=None)")

    event_map = getattr(cls, "EVENT_MAP", None)
    if event_map is not None and not (
        isinstance(event_map, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in event_map.items())
    ):
        problems.append("EVENT_MAP must be a dict of str -> str")

    return problems


def assert_provider_conforms(cls: Any, base_class: type) -> None:
    """Raise AssertionError listing every problem found by provider_problems(). For use in provider tests."""
    problems = provider_problems(cls, base_class)
    if problems:
        name = getattr(cls, "__name__", repr(cls))
        listing = "\n  - ".join(problems)
        raise AssertionError(f"{name} does not conform:\n  - {listing}")


def _timed(method: Callable) -> Callable:
    @functools.wraps(method)
    async def wrapped(self, *args, **kwargs):
        start = time.perf_counter()
        db_before = peek_db_time()
        try:
            return await method(self, *args, **kwargs)
        finally:
            time_provider_call((time.perf_counter() - start) * 1000, db_before)
    return wrapped


class TimedProviderMixin:
    """Mix in alongside ABC on a provider/backend base class
    (`class PaymentProvider(TimedProviderMixin, ABC)`) to time every async
    public method any concrete subclass defines -- once, at class creation,
    not per instance and not per call site. Stripe/Razorpay/Square, S3,
    Twilio, SES, ... need zero code of their own; a future provider gets
    timing automatically the moment it subclasses the same base everything
    else already does.

    Populates request_steps.provider_duration_ms -- nested DB time (providers route
    their own domain data through the CRUD engine via _kirak_* helpers) is
    subtracted out by provider_timing.time_provider_call, so this and
    db_duration_ms don't overlap.
    """

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        for name, method in list(vars(cls).items()):
            if name.startswith("_"):
                continue
            if getattr(method, "__isabstractmethod__", False):
                continue  # placeholder on the ABC itself, not a real call site
            if not inspect.iscoroutinefunction(method):
                continue
            setattr(cls, name, _timed(method))
