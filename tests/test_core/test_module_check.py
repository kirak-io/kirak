# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""An install check must not import what it checks: find_spec("mcp.server.mcpserver") imports
the mcp and mcp.server packages, which load most of the MCP SDK (2 s on every `kirak catalog`
and every `import kirak`)."""
import importlib
import subprocess
import sys

import pytest

from kirak.core.module_check import module_exists

PROBE = "kmc_probe"


@pytest.fixture
def probe(tmp_path, monkeypatch):
    """A package whose __init__ files fail if run, with a module two levels down."""
    package = tmp_path / PROBE
    (package / "sub").mkdir(parents=True)
    (package / "__init__.py").write_text("raise RuntimeError('parent __init__ ran')\n")
    (package / "sub" / "__init__.py").write_text("raise RuntimeError('sub __init__ ran')\n")
    (package / "sub" / "leaf.py").write_text("")
    (package / "plain.py").write_text("")
    (tmp_path / "kmc_ns" / "part").mkdir(parents=True)
    (tmp_path / "kmc_ns" / "part" / "mod.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    yield
    for name in [m for m in sys.modules if m.split(".")[0] in (PROBE, "kmc_ns")]:
        del sys.modules[name]


def test_a_nested_module_is_found_without_running_its_parents(probe):
    assert module_exists(f"{PROBE}.sub.leaf")
    assert PROBE not in sys.modules


def test_a_missing_leaf_is_not_found(probe):
    assert not module_exists(f"{PROBE}.sub.missing")


def test_a_child_of_a_plain_module_is_not_found(probe):
    assert not module_exists(f"{PROBE}.plain.child")


def test_a_missing_top_level_package_is_not_found():
    assert not module_exists("kmc_not_installed.anything")


def test_a_top_level_module_is_found(probe):
    assert module_exists(PROBE)
    assert PROBE not in sys.modules


def test_a_namespace_package_is_walked(probe):
    assert module_exists("kmc_ns.part.mod")
    assert not module_exists("kmc_ns.part.missing")


def _fresh(code: str) -> str:
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout.strip().splitlines()[-1]


@pytest.mark.skipif(not module_exists("mcp.server.mcpserver"), reason="needs the MCP SDK v2 (kirak[mcp])")
def test_import_kirak_and_the_catalog_do_not_load_the_mcp_sdk():
    loaded = _fresh("import sys; from kirak import catalog; catalog.installed_catalog(); "
                    "print('mcp' in sys.modules)")
    assert loaded == "False"
