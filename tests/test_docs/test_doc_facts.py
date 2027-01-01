# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Facts written by hand in the docs match the code: pip extras, module calls, CLI commands,
environment variables and JSON config blocks.

The generated reference pages are checked by tests/test_catalog/test_generated_docs.py. These
tests cover what the prose repeats, which is where docs drift: a renamed extra, a removed
method or config key, an old env var. Each test lists every stale mention with file:line.
"""
import importlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Set, Tuple

import pytest
import typer.main

from kirak.catalog.specs import MODULES_BY_NAME
from kirak.schemas import load_schema

tomllib = pytest.importorskip("tomllib")
jsonschema = pytest.importorskip("jsonschema")

ROOT = Path(__file__).resolve().parents[2]
# A generated table inside a hand-written page (scripts/gen_reference.py).
GENERATED_TABLE = re.compile(r"^<!-- TABLE START: [^\n]*-->$(.*?)^<!-- TABLE END: ", re.MULTILINE | re.DOTALL)

# Hand-written pages, plus the examples and README users copy from.
PROSE = sorted(
    list((ROOT / "docs").rglob("*.md"))
    + [ROOT / "README.md", ROOT / "examples" / "README.md"]
    + list((ROOT / "examples").glob("*.py"))
)

# The class behind kirak.<name> for each module.
MODULE_CLASSES = {
    "ai": "kirak.ai:AI",
    "auth": "kirak.auth:Auth",
    "integrations": "kirak.integrations:IntegrationsModule",
    "mcp": "kirak.mcp.module:MCP",
    "monitoring": "kirak.monitoring:Monitoring",
    "notifications": "kirak.notifications:Notifications",
    "payments": "kirak.payments:Payments",
    "scheduler": "kirak.scheduler:Scheduler",
    "storage": "kirak.storage:Storage",
    "vector": "kirak.vector:Vector",
}

EXTRA = re.compile(r"kirak\[([a-z0-9,\s-]+)\]")
MODULE_CALL = re.compile(r"\bkirak\.([a-z_]+)\.([a-z_][a-z0-9_]*)\(")
CLI = re.compile(r"`kirak ((?:[a-z][a-z-]*)(?: [a-z][a-z-]*)*)")
_ENV_PART = r"(?:[A-Z0-9]+|<[A-Z_]+>)"
ENV = re.compile(rf"\bKIRAK_{_ENV_PART}(?:_{_ENV_PART})*")
PLACEHOLDER = re.compile(r"<[A-Z_]+>")
FENCE = re.compile(r"^```(\w*)[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)


def _lines(paths: List[Path]) -> Iterator[Tuple[str, int, str]]:
    for path in paths:
        where = path.relative_to(ROOT).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            yield where, number, line


def _report(found: List[str]) -> str:
    return f"{len(found)} stale mention(s):\n" + "\n".join(found)


# A line that says a name is gone or not built yet may still name it.
RETIRED = re.compile(r"\b(?:removed|no longer|there is no|planned)\b", re.IGNORECASE)


def _stale(pattern: re.Pattern, known, paths: List[Path] = PROSE) -> List[str]:
    """file:line and the mention, for every match of `pattern` that `known` rejects."""
    found = []
    for where, number, line in _lines(paths):
        if RETIRED.search(line):
            continue
        for match in pattern.finditer(line):
            if not known(match):
                found.append(f"{where}:{number}: {match.group(0)}")
    return found


# ---------------------------------------------------------------------------
# pip extras
# ---------------------------------------------------------------------------

def _extras() -> Set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return set(project["optional-dependencies"])


def test_every_pip_extra_exists():
    extras = _extras()
    code = sorted((ROOT / "kirak").rglob("*.py"))

    def known(match):
        return all(name.strip() in extras for name in match.group(1).split(",") if name.strip())

    stale = _stale(EXTRA, known, PROSE + code)
    assert not stale, _report(stale)


# ---------------------------------------------------------------------------
# kirak.<module>.<method>(...)
# ---------------------------------------------------------------------------

def _module_members() -> Dict[str, Set[str]]:
    members = {}
    for name, path in MODULE_CLASSES.items():
        module, cls = path.split(":")
        try:
            public = {m for m in dir(getattr(importlib.import_module(module), cls)) if not m.startswith("_")}
        except ImportError:
            continue  # optional extra not installed; skip this module's check
        operations = {op.name for op in MODULES_BY_NAME[name].operations}
        members[name] = public | operations
    return members


def test_module_classes_cover_every_module():
    assert set(MODULE_CLASSES) == set(MODULES_BY_NAME)


def test_every_module_call_exists():
    members = _module_members()

    def known(match):
        module, method = match.groups()
        return module not in members or method in members[module]

    stale = _stale(MODULE_CALL, known)
    assert not stale, _report(stale)


# ---------------------------------------------------------------------------
# kirak CLI commands
# ---------------------------------------------------------------------------

def _cli_commands() -> Set[str]:
    from kirak.cli import _app

    paths = set()

    def walk(command, prefix):
        for name, sub in getattr(command, "commands", {}).items():
            path = f"{prefix} {name}".strip()
            paths.add(path)
            walk(sub, path)

    walk(typer.main.get_command(_app), "")
    return paths


def test_every_cli_command_exists():
    commands = _cli_commands()

    groups = {c.rsplit(" ", 1)[0] for c in commands if " " in c}

    def known(match):
        # Walk down while the words name commands; the word after a plain command is an
        # argument (`kirak providers storage`), but after a group it must be a subcommand.
        path = ""
        for word in match.group(1).split():
            candidate = f"{path} {word}".strip()
            if candidate in commands:
                path = candidate
                continue
            return bool(path) and path not in groups
        return True

    stale = _stale(CLI, known)
    assert not stale, _report(stale)


# ---------------------------------------------------------------------------
# KIRAK_* environment variables
# ---------------------------------------------------------------------------

def _declared_env_names() -> Set[str]:
    """Every KIRAK_* name Kirak reads, a computed part as <X>: the generated tables (from the
    catalog), plus the literals and f-strings in the code and in Kirak's own test suite."""
    names = set()
    for page in (ROOT / "docs").rglob("*.md"):
        for table in GENERATED_TABLE.findall(page.read_text(encoding="utf-8")):
            names |= {m.group(0) for m in ENV.finditer(table)}
    for path in list((ROOT / "kirak").rglob("*.py")) + list((ROOT / "tests").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        names |= set(re.findall(r"[\"'](KIRAK_[A-Z0-9_]+)[\"']", text))
        # Only a computed name read from the environment; the provider prefixes are checked
        # below, and core/manifest.py builds retired names Kirak no longer reads.
        for computed in re.findall(r"(?:getenv|environ\.get)\(\s*f[\"'](KIRAK_[A-Z0-9_]*\{[^\"']+)[\"']", text):
            names.add(re.sub(r"\{[^}]*\}", "<X>", computed))
    return names


def _provider_env_prefixes() -> Set[str]:
    return {kind.env_prefix for module in MODULES_BY_NAME.values() for kind in module.provider_kinds}


def _as_regex(name: str, wildcard: str) -> re.Pattern:
    return re.compile(wildcard.join(re.escape(p) for p in PLACEHOLDER.split(name)) + r"\Z")


def test_every_env_var_is_declared():
    declared = _declared_env_names()
    declared_patterns = [_as_regex(n, "[A-Z0-9_]+") for n in declared]
    provider_prefixes = _provider_env_prefixes()

    def known(match):
        name = match.group(0)
        if match.string[match.end():match.end() + 1] == "_":
            # A prefix: "KIRAK_AUTH_*", "KIRAK_NOTIFICATION_...".
            return any(d.startswith(name + "_") for d in declared)
        if "<" in name:
            # A doc's own pattern. Under a provider prefix it describes the naming rule, which a
            # custom provider's own secret fields follow too.
            if any(name.startswith(prefix + "_<") for prefix in provider_prefixes):
                return True
            pattern = _as_regex(name, "[A-Z0-9_<>]+")
            return any(pattern.match(d) for d in declared)
        return any(p.match(name) for p in declared_patterns)

    stale = _stale(ENV, known)
    assert not stale, _report(stale)


# ---------------------------------------------------------------------------
# JSON config blocks
# ---------------------------------------------------------------------------

def _schemas_for(block: Dict) -> List[str]:
    """The Kirak files a JSON block may be part of, by its keys. A block that fits more than
    one ({"rate_limit": ...} is in both a model and kirak.json) must be valid for one of them."""
    keys = set(block)
    values = list(block.values())
    if values and all(isinstance(v, dict) and {"table", "schema"} & set(v) for v in values):
        return ["models"]  # models.json: model name -> model
    for name, marker in (("agent", {"model"}), ("mcp", {"tools", "description"}), ("model", {"table", "schema"})):
        if marker <= keys:
            return [name]
    return [name for name in ("manifest", "model", "agent")
            if keys <= set(load_schema(name)["properties"])]


def _blocks() -> Iterator[Tuple[str, Dict]]:
    for path in PROSE:
        if path.suffix != ".md":
            continue
        text = path.read_text(encoding="utf-8")
        for match in FENCE.finditer(text):
            if match.group(1) != "json":
                continue
            try:
                block = json.loads(match.group(2))
            except ValueError:
                continue  # a partial snippet ("...") or JSON with comments
            if isinstance(block, dict):
                line = text.count("\n", 0, match.start()) + 1
                yield f"{path.relative_to(ROOT).as_posix()}:{line}", block


def test_json_blocks_match_their_schema():
    problems = []
    for where, block in _blocks():
        candidates = {name: _errors(name, block) for name in _schemas_for(block)}
        if not candidates or any(not errors for errors in candidates.values()):
            continue
        for name, errors in candidates.items():
            problems.extend(f"{where} ({name}) {error}" for error in errors)
    assert not problems, _report(problems)


def _errors(name: str, block: Dict) -> List[str]:
    # A doc shows part of a file (a model with only its access rules), so required keys may be
    # left out at any level; a wrong key, type or value is still an error.
    errors = []
    for error in jsonschema.Draft7Validator(load_schema(name), registry=_registry()).iter_errors(block):
        if error.validator == "required":
            continue
        path = "/".join(str(p) for p in error.absolute_path)
        errors.append(f"{path}: {error.message[:200]}")
    return errors


def _registry():
    from kirak.schemas import _registry as registry

    return registry()


def _model_blocks() -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Each complete model a doc shows (a models/<name>.json file, or one entry of a models.json
    wrapper), by where it is."""
    for where, block in _blocks():
        kinds = _schemas_for(block)
        if kinds == ["model"] and {"table", "schema"} <= set(block):
            yield where, {"example": block}
        elif kinds == ["models"]:
            yield where, {name: model for name, model in block.items() if {"table", "schema"} <= set(model)}


def _model_errors(models: Dict[str, Any]) -> List[str]:
    from kirak.validation.models import check_models

    return [f"{p.code}: {p.message[:160]}" for p in check_models(models) if p.severity == "error"]


def test_model_examples_pass_the_startup_checks():
    """A model example passes what startup checks, not only its schema: an access condition
    on a field the model does not have, or with a quoted string, would refuse to start."""
    problems = [f"{where} {error}" for where, models in _model_blocks() for error in _model_errors(models)]
    assert not problems, _report(problems)


def test_complete_model_examples_have_an_index():
    """A model shown with its schema and access is one users copy whole; without `indexes`,
    `kirak validate` refuses it."""
    from kirak.validation.models import INDEX_MISSING, check_models

    missing = [where for where, models in _model_blocks()
               for problem in check_models({k: v for k, v in models.items() if "access" in v}, extra=True)
               if problem.code == INDEX_MISSING]
    assert not missing, _report(missing)


def test_the_model_check_catches_a_broken_example():
    broken = {"posts": {"table": "posts", "schema": {"title": {"type": "string"}},
                        "access": {"update": [{"role": "user", "condition": "author_id = {user_id}"}]}}}
    assert _model_errors(broken)


# ---------------------------------------------------------------------------
# Old-vs-new and roadmap wording about Kirak itself
# ---------------------------------------------------------------------------

# The docs describe current behaviour only: no history of Kirak's own changes and no promise of
# what comes later. A vendor's own history
# ("Brevo (formerly Sendinblue)") is fine; so is runtime state ("a token that is no longer valid").
OLD_OR_LATER = re.compile(
    r"\b(used to be|previously|was renamed|renamed from|deprecated|older name|when Kirak still|"
    r"backward[- ]compat\w*|not (?:yet )?supported yet|not yet supported|not yet configurable|"
    r"no longer supported|in a future (?:release|version))\b",
    re.IGNORECASE,
)
# (page, text on the line) that is about a vendor or plain English, not Kirak's history.
WORDING_ALLOWED = {
    ("docs/modules/payments/paypal.md", "`PAYMENT.CAPTURE.DENIED` (the older name)"),
    ("docs/reference/redis.md", "previously-cached"),
}


HEADING = re.compile(r"^#{1,6} +(.+?) *#*$", re.MULTILINE)
PAGE_LINK = re.compile(r"\]\(([^)\s:]*?)#([^)\s]+)\)")


def _anchors(path: Path) -> Set[str]:
    """The ids GitHub and kirak.io give a page's headings."""
    text = FENCE.sub("", path.read_text(encoding="utf-8"))
    anchors: Set[str] = set(re.findall(r'<a (?:id|name)="([^"]+)"', text))
    for heading in HEADING.findall(text):
        heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        slug = base = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        repeat = 0
        while slug in anchors:
            repeat += 1
            slug = f"{base}-{repeat}"
        anchors.add(slug)
    return anchors


def test_links_to_a_section_find_it():
    broken = []
    for path in PROSE:
        if path.suffix != ".md":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for page, anchor in PAGE_LINK.findall(line):
                target = (path.parent / page).resolve() if page else path
                if target.suffix == ".md" and (not target.is_file() or anchor not in _anchors(target)):
                    broken.append(f"{path.relative_to(ROOT).as_posix()}:{number}: {page}#{anchor}")
    assert not broken, _report(broken)


def test_no_old_vs_new_or_roadmap_wording():
    found = []
    for where, number, line in _lines([p for p in PROSE if p.suffix == ".md"]):
        match = OLD_OR_LATER.search(line)
        if match and not any(where == page and text in line for page, text in WORDING_ALLOWED):
            found.append(f"{where}:{number}: {match.group(0)}")
    assert not found, _report(found)
