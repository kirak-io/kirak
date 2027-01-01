# SPDX-License-Identifier: Apache-2.0
"""Every example app can be started with `python <file>` and is listed in the examples README."""

import ast
import inspect
import json
import re

import pytest

from kirak import Kirak

from .test_custom_provider_examples import EXAMPLES

SCRIPTS = sorted(EXAMPLES.glob("*.py"))
APPS = [p for p in SCRIPTS if re.search(r"^app = ", p.read_text(encoding="utf-8"), re.MULTILINE)]


@pytest.mark.parametrize("path", APPS, ids=lambda p: p.name)
def test_an_example_app_starts_itself(path):
    source = path.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in source
    assert re.search(rf'uvicorn\.run\(\s*"{path.stem}:app"', source)


def test_the_examples_readme_lists_every_script():
    listed = re.findall(r"^\| \[`(\w+\.py)`\]", (EXAMPLES / "README.md").read_text(encoding="utf-8"), re.MULTILINE)
    assert sorted(listed) == [p.name for p in SCRIPTS]


def test_the_root_readme_states_the_number_of_scripts():
    text = (EXAMPLES.parent / "README.md").read_text(encoding="utf-8")
    assert f"folder has {len(SCRIPTS)} runnable" in text


def test_the_shared_models_folder_has_models():
    assert list((EXAMPLES / "models").glob("*.json"))


# Kirak facade method -> the keys that are arguments, never filters or fields
FACADE_ARGUMENTS = {
    "fetch": {"where", "data", "limit", "offset", "page", "order_by", "order", "select", "select_fields"},
    "count": {"where", "group_by"},
    "exists": {"where"},
    "create": {"where", "data"},
    "update": {"where", "data"},
    "upsert": {"where", "data", "conflict_columns", "update_columns"},
    "delete": {"where", "chunk_size"},
    "destroy": {"where", "chunk_size"},
}


def _facade_calls(path):
    """(call, method) for every `kirak.<method>(...)` or `_kirak.<method>(...)` in a file."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        owner = getattr(node.func.value, "id", None) or getattr(node.func.value, "attr", None)
        if owner in ("kirak", "_kirak") and node.func.attr in FACADE_ARGUMENTS:
            yield node, node.func.attr


@pytest.mark.parametrize("path", sorted(EXAMPLES.rglob("*.py")), ids=lambda p: str(p.relative_to(EXAMPLES)))
def test_facade_calls_match_the_facade(path):
    """fetch("users", {"limit": 10}) looks right but is refused: limit is read as a filter."""
    problems = []
    for call, method in _facade_calls(path):
        placeholders = [None] * len(call.args), {k.arg: None for k in call.keywords if k.arg}
        inspect.signature(getattr(Kirak, method)).bind(None, *placeholders[0], **placeholders[1])
        for literal in (a for a in call.args if isinstance(a, ast.Dict)):
            keys = {k.value for k in literal.keys if isinstance(k, ast.Constant)}
            problems += [f"line {call.lineno}: {method}() has {k!r} in a dict" for k in keys & FACADE_ARGUMENTS[method]]
    assert not problems


KIRAK_MODELS = {name for f in (EXAMPLES.parent / "kirak").rglob("*_models.json")
                for name in json.loads(f.read_text(encoding="utf-8"))}
SHARED_MODELS = {p.stem for p in (EXAMPLES / "models").glob("*.json")}


@pytest.mark.parametrize("path", APPS, ids=lambda p: p.name)
def test_the_models_an_example_uses_exist(path):
    """The apps load models/: a facade call on any other model answers 404."""
    used = {call.args[0].value for call, _ in _facade_calls(path)
            if call.args and isinstance(call.args[0], ast.Constant)}
    assert used <= SHARED_MODELS | KIRAK_MODELS


RAW_SQL = {"execute_query", "execute_many", "get_db_connection"}
PUBLIC_RAW_SQL_ROUTES = {"health_check"}  # SELECT 1: reads no rows


def _open_raw_sql_routes(source):
    """The routes that use raw SQL, which skips access rules, without a `requires(...)` guard."""
    tree = ast.parse(source)
    guards = {t.id for n in tree.body if isinstance(n, ast.Assign) and "requires(" in ast.unparse(n.value)
              for t in n.targets if isinstance(t, ast.Name)}
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        routes = [d for d in node.decorator_list if ast.unparse(d).startswith("app.")]
        raw = any(isinstance(n, ast.Attribute) and n.attr in RAW_SQL for n in ast.walk(node))
        guarded = any(isinstance(n, ast.Name) and n.id in guards for d in routes for n in ast.walk(d))
        if routes and raw and not guarded and node.name not in PUBLIC_RAW_SQL_ROUTES:
            yield node.name


@pytest.mark.parametrize("path", APPS, ids=lambda p: p.name)
def test_raw_sql_routes_check_the_caller(path):
    assert list(_open_raw_sql_routes(path.read_text(encoding="utf-8"))) == []
