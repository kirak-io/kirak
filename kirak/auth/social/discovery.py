# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The social login backends available to a project, read from the installed packages.

social-core (a base dependency of kirak) ships every backend's code; Kirak adds its own
in kirak/auth/social/backends/, which win over a social-core backend of the same name.
The backend files are parsed, not imported: that is fast (about 0.5 s, once per
process), works for a backend whose optional packages are missing (saml, shopify), and
always matches the installed version -- there is no list to regenerate after an upgrade.
A backend class is imported only when a project enables it (Auth startup).
"""
from __future__ import annotations

import ast
import importlib.util
import re
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SOCIAL_CORE_PACKAGE = "social_core.backends"
KIRAK_PACKAGE = "kirak.auth.social.backends"
SOCIAL_CORE_DISTRIBUTION = "social-auth-core"

# Protocol of a backend, from the first of these base classes found in its ancestry.
_PROTOCOL_BASES = (
    ("OpenIdConnectAuth", "openid_connect"),
    ("BaseOAuth2", "oauth2"),
    ("BaseOAuth1", "oauth1"),
    ("OpenIdAuth", "openid"),
    ("SAMLAuth", "saml"),
)
OTHER_PROTOCOL = "other"
PKCE_BASE = "BaseOAuth2PKCE"
# A sign-in starts by redirecting the browser to the provider, which social-core's `auth_url` builds. The
# base class (BaseAuth) only raises "Implement in subclass"; a backend that never defines it has no flow.
AUTH_URL_METHOD = "auth_url"
BASE_AUTH = "BaseAuth"
# Defines auth_url and still cannot sign anyone in.
NOT_A_SIGN_IN = {
    "twilio": "it only connects a Twilio account to a user who is already signed in",
}
NO_REDIRECT_REASON = "social-core defines no redirect sign-in for it"
NO_REDIRECT_REASONS = {
    "telegram": ("social-core's backend is Telegram's old login widget, which has no redirect, and Telegram's "
                 "current OpenID Connect login sends no email; Telegram is not supported yet"),
}

# Modules defining the protocol base classes: the settings they read (SCOPE, KEY,
# SECRET, ...) are common to every backend and are not listed per backend.
_GENERIC_MODULES = {"base", "oauth", "open_id", "open_id_connect", "legacy"}

# Settings every backend has, which Kirak supplies (kirak.json / environment) or which
# are optional tuning common to all backends.
_STANDARD_SETTINGS = {"KEY", "SECRET", "SCOPE", "REDIRECT_URI"}

# Extras of social-auth-core that add packages, and whose name matches the backend
# module(s) that need them (saml.py, shopify.py, google_onetap.py).
_EXTRA_EXCLUDED = {"all", "allpy3", "dev"}


@dataclass(frozen=True)
class SocialBackend:
    name: str                       # the name used in kirak.json auth.social_providers
    class_path: str                 # "package.module.ClassName"
    source: str                     # "social-core" or "kirak"
    protocol: str                   # oauth2, oauth1, openid_connect, openid, saml, other
    settings_read: Tuple[str, ...]  # social-core settings beyond KEY/SECRET/SCOPE/REDIRECT_URI
    settings_with_default: Tuple[str, ...] = ()  # of those, the ones always read with a default
    missing_packages: Tuple[str, ...] = ()     # of the extra's packages, the ones not installed here
    install_hint: Optional[str] = None         # the install command, only when packages are missing
    doc: str = ""
    pkce: bool = False              # the code exchange sends a PKCE code_verifier (BaseOAuth2PKCE)
    redirect_flow: bool = True      # /login can redirect the browser to the provider
    extra: Optional[str] = None     # the social-auth-core extra it needs ("saml", "google-onetap", ...)

    @property
    def requires_install(self) -> Optional[str]:
        """The install command for its extra, whether or not it is installed here."""
        return f'pip install "{SOCIAL_CORE_DISTRIBUTION}[{self.extra}]"' if self.extra else None


@dataclass
class _Class:
    module: str
    name: str
    bases: List[str]
    backend_name: Optional[str]
    settings: set = field(default_factory=set)
    settings_without_default: set = field(default_factory=set)
    doc: str = ""
    defines_auth_url: bool = False


def _package_dir(package: str) -> Optional[Path]:
    spec = importlib.util.find_spec(package)
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(list(spec.submodule_search_locations)[0])


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


# self.setting("NAME") or self.setting("NAME", default); group 2 is ")" when there is no default.
_SETTING_CALL = re.compile(r"""\.setting\(\s*["']([A-Za-z0-9_]+)["']\s*(\)|,)""")


def _settings_read(class_node: ast.ClassDef, lines: List[str]) -> Tuple[set, set]:
    """Names passed to self.setting("NAME", ...) in the class body, and those read at
    least once without a default.

    A regex over the class's lines: walking every AST node of ~200 files is several
    times slower, and this runs at startup when a project enables social login.
    """
    body = "\n".join(lines[class_node.lineno - 1:class_node.end_lineno])
    calls = _SETTING_CALL.findall(body)
    return {name for name, _ in calls}, {name for name, end in calls if end == ")"}


def _first_line(doc: Optional[str]) -> str:
    return doc.strip().splitlines()[0] if doc and doc.strip() else ""


def _backend_name(class_node: ast.ClassDef) -> Optional[str]:
    for statement in class_node.body:
        if not isinstance(statement, ast.Assign) or not isinstance(statement.value, ast.Constant):
            continue
        if any(isinstance(t, ast.Name) and t.id == "name" for t in statement.targets):
            value = statement.value.value
            return value if isinstance(value, str) and value else None
    return None


def _parse_package(package: str) -> List[_Class]:
    root = _package_dir(package)
    if root is None:
        return []
    classes = []
    for path in sorted(root.rglob("*.py")):
        module = ".".join((package, *path.relative_to(root).with_suffix("").parts))
        module = module.removesuffix(".__init__")
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tree = ast.parse(text)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                settings, without_default = _settings_read(node, lines)
                classes.append(_Class(
                    module=module,
                    name=node.name,
                    bases=[_base_name(b) for b in node.bases],
                    backend_name=_backend_name(node),
                    settings=settings,
                    settings_without_default=without_default,
                    doc=_first_line(ast.get_docstring(node)),
                    defines_auth_url=any(isinstance(item, ast.FunctionDef) and item.name == AUTH_URL_METHOD
                                         for item in node.body),
                ))
    return classes


def _ancestry(cls: _Class, by_name: Dict[str, _Class]) -> List[_Class]:
    """cls and its ancestors defined in the parsed packages, nearest first."""
    seen, order, queue = set(), [], [cls]
    while queue:
        current = queue.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        order.append(current)
        queue.extend(by_name[b] for b in current.bases if b in by_name)
    return order


def _protocol(cls: _Class, by_name: Dict[str, _Class]) -> str:
    names = {c.name for c in _ancestry(cls, by_name)}
    names |= {b for c in _ancestry(cls, by_name) for b in c.bases}
    for base, protocol in _PROTOCOL_BASES:
        if base in names:
            return protocol
    return OTHER_PROTOCOL


def _does_pkce(cls: _Class, by_name: Dict[str, _Class]) -> bool:
    return any(PKCE_BASE in c.bases for c in _ancestry(cls, by_name))


def _has_redirect_flow(cls: _Class, by_name: Dict[str, _Class]) -> bool:
    if cls.backend_name in NOT_A_SIGN_IN:
        return False
    return any(c.defines_auth_url and c.name != BASE_AUTH for c in _ancestry(cls, by_name))


def no_redirect_problem(backend: "SocialBackend") -> Optional[str]:
    """Why an enabled provider cannot start a sign-in, or None when it can."""
    if backend.redirect_flow:
        return None
    reason = NOT_A_SIGN_IN.get(backend.name) or NO_REDIRECT_REASONS.get(backend.name, NO_REDIRECT_REASON)
    return (f"Social provider '{backend.name}' cannot start a sign-in: {reason}. "
            "Remove it from auth.social_providers.")


def _module_stem(module: str) -> str:
    return module.rsplit(".", 1)[-1]


def _requirement_name(requirement: str) -> str:
    return re.split(r"[<>=!~;\[ ]", requirement.strip(), maxsplit=1)[0]


@lru_cache(maxsize=1)
def _social_core_extras() -> Dict[str, Tuple[str, ...]]:
    """social-auth-core extra -> the distributions it adds (only extras that add any)."""
    try:
        requirements = importlib_metadata.requires(SOCIAL_CORE_DISTRIBUTION) or []
    except importlib_metadata.PackageNotFoundError:
        return {}
    extras: Dict[str, List[str]] = {}
    for requirement in requirements:
        match = re.search(r"""extra\s*==\s*["']([^"']+)["']""", requirement)
        if match and match.group(1) not in _EXTRA_EXCLUDED:
            extras.setdefault(match.group(1), []).append(_requirement_name(requirement))
    return {extra: tuple(names) for extra, names in extras.items() if names}


def _installed(distribution: str) -> bool:
    try:
        importlib_metadata.distribution(distribution)
        return True
    except importlib_metadata.PackageNotFoundError:
        return False


def _missing_packages(module: str) -> Tuple[Optional[str], Tuple[str, ...]]:
    """The social-auth-core extra a backend module needs, and its packages not installed."""
    stem = _module_stem(module).replace("_", "-")
    for extra, packages in _social_core_extras().items():
        if stem == extra or stem.startswith(extra + "-"):
            return extra, tuple(p for p in packages if not _installed(p))
    return None, ()


def _collect(classes: List[_Class], source: str, by_name: Dict[str, _Class]) -> Dict[str, SocialBackend]:
    backends: Dict[str, SocialBackend] = {}
    # A few social-core modules define two classes with the same name (twitch, fitbit,
    # helmholtz). The class whose name sorts last wins, as it did in the generated
    # catalog this replaces, so a project keeps the backend it had.
    for cls in sorted(classes, key=lambda c: (c.module, c.name)):
        if cls.backend_name is None:
            continue
        settings, without_default = set(), set()
        for ancestor in _ancestry(cls, by_name):
            if _module_stem(ancestor.module) not in _GENERIC_MODULES:
                settings |= ancestor.settings
                without_default |= ancestor.settings_without_default
        extra, missing = _missing_packages(cls.module) if source == "social-core" else (None, ())
        backends[cls.backend_name] = SocialBackend(
            name=cls.backend_name,
            class_path=f"{cls.module}.{cls.name}",
            source=source,
            protocol=_protocol(cls, by_name),
            settings_read=tuple(sorted(settings - _STANDARD_SETTINGS)),
            settings_with_default=tuple(sorted(settings - without_default - _STANDARD_SETTINGS)),
            missing_packages=missing,
            install_hint=f'pip install "{SOCIAL_CORE_DISTRIBUTION}[{extra}]"' if missing else None,
            doc=cls.doc,
            pkce=_does_pkce(cls, by_name),
            redirect_flow=_has_redirect_flow(cls, by_name),
            extra=extra,
        )
    return backends


@lru_cache(maxsize=1)
def social_backends() -> Dict[str, SocialBackend]:
    """Every social login backend by name: social-core's, then Kirak's (which win)."""
    social_core_classes = _parse_package(SOCIAL_CORE_PACKAGE)
    kirak_classes = _parse_package(KIRAK_PACKAGE)
    by_name = {c.name: c for c in social_core_classes}
    by_name.update({c.name: c for c in kirak_classes})
    backends = _collect(social_core_classes, "social-core", by_name)
    backends.update(_collect(kirak_classes, "kirak", by_name))
    return dict(sorted(backends.items()))


def find_backend(name: str) -> Optional[SocialBackend]:
    """A backend by the name used in kirak.json; case-insensitive (social-core has "matWerk")."""
    backends = social_backends()
    if name in backends:
        return backends[name]
    wanted = name.lower()
    return next((b for key, b in backends.items() if key.lower() == wanted), None)
