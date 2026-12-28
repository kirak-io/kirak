# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An optional module that kirak.json enables but that did not import is named at
startup with the reason: the extra to install, or the import error of a bug in the module.
Before, every import failure was swallowed and startup said only "unknown or unavailable
values: {'mcp'}", without the install hint and without the traceback of a real bug."""
import subprocess
import sys
import textwrap

import pytest

from kirak.kirak_instance import Kirak


@pytest.fixture
def unavailable(monkeypatch):
    monkeypatch.setattr(Kirak, "unavailable_modules", {})
    return Kirak.unavailable_modules


def test_a_missing_third_party_package_is_a_missing_extra():
    assert Kirak.is_missing_extra(ModuleNotFoundError("No module named 'mcp'", name="mcp"))
    assert not Kirak.is_missing_extra(ModuleNotFoundError("x", name="kirak.mcp.nope"))
    assert not Kirak.is_missing_extra(RuntimeError("boom"))


def test_a_module_without_its_extra_names_the_install_command(unavailable):
    unavailable["mcp"] = ModuleNotFoundError("No module named 'mcp'", name="mcp")
    assert Kirak.module_problem("mcp") == "'mcp' is not installed (No module named 'mcp'): pip install \"kirak[mcp]\""


def test_a_module_that_failed_on_a_bug_names_the_error(unavailable):
    unavailable["vector"] = RuntimeError("boom")
    problem = Kirak.module_problem("vector")
    assert "'vector' failed to import: RuntimeError: boom" in problem and "traceback" in problem


def test_an_unknown_name_lists_the_modules(unavailable):
    problem = Kirak.module_problem("mpc")
    assert problem.startswith("'mpc' is not a Kirak module") and "mcp" in problem
    assert Kirak.module_problem("auth").startswith("'auth' is not a Kirak module")  # always on, not listed



def test_a_registered_module_without_its_packages_is_not_installed(monkeypatch):
    """Regression: monitoring registers without aiosqlite, so startup let it through and it
    failed later in monitoring.start() with a traceback instead of the install hint."""
    import importlib.util

    from kirak.kirak_instance import Kirak

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: None if name == "aiosqlite" else real_find_spec(name, *a))
    assert Kirak.module_installed("monitoring") is False
    assert "pip install \"kirak[monitoring]\"" in Kirak.module_problem("monitoring")
    assert Kirak.module_installed("notmodule") is True

def _import_kirak_with(blocker: str, then: str = "") -> subprocess.CompletedProcess:
    """Import kirak in a fresh interpreter whose imports go through `blocker` (the body of a
    meta path finder's find_spec, with `name` in scope), then run the line `then`."""
    code = "\n".join([
        "import sys",
        "class _Block:",
        "    def find_spec(self, name, path=None, target=None):",
        textwrap.indent(blocker, " " * 8),
        "        return None",
        "sys.meta_path.insert(0, _Block())",
        "import kirak",
        "from kirak.kirak_instance import Kirak",
        "Kirak.load_builtin_modules()",
        "print(sorted(Kirak.unavailable_modules))",
        "for name in sorted(Kirak.unavailable_modules):",
        "    print(Kirak.module_problem(name))",
        then,
    ])
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)


def test_import_without_an_extras_package():
    # kirak.ai imports without pydantic_ai (the ai extra): its install check finds it
    # missing, and enabling it is the same startup error.
    result = _import_kirak_with('if name == "pydantic_ai" or name.startswith("pydantic_ai."):\n'
                                '    raise ModuleNotFoundError(f"No module named {name!r}", name=name)',
                                "print(Kirak.module_installed('ai'), Kirak.module_problem('ai'))")
    assert result.returncode == 0, result.stderr
    assert "False 'ai' is not installed" in result.stdout
    assert 'pip install "kirak[ai]"' in result.stdout
    assert "failed to import" not in result.stderr  # an extra that is not installed is not logged


def test_import_with_a_bug_in_a_module_logs_it():
    result = _import_kirak_with('if name == "kirak.vector.vector":\n'
                                '    raise RuntimeError("boom in vector")')
    assert result.returncode == 0, result.stderr
    assert "['vector']" in result.stdout
    assert "'vector' failed to import: RuntimeError: boom in vector" in result.stdout
    assert "Optional module kirak.vector failed to import" in result.stderr
    assert "Traceback" in result.stderr
