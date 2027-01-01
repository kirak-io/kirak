# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every cap on a dependency with a reported advisory admits the release that fixes it, in
the base dependencies and in every extra. A cap that excludes the fix fails here."""
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

# Name -> first release without the advisory (pip-audit, 2026-11-26).
FIXED_IN = {"Pillow": "13.0.0", "social-auth-core": "6.2.0"}


def _requirements():
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    lines = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        lines.extend(extra)
    return [Requirement(line) for line in lines]


@pytest.mark.parametrize("name", sorted(FIXED_IN))
def test_every_requirement_admits_the_fixed_release(name):
    target = canonicalize_name(name)
    matching = [req for req in _requirements() if canonicalize_name(req.name) == target]
    assert matching, f"{name} is not a declared dependency"
    for req in matching:
        assert req.specifier.contains(FIXED_IN[name]), (
            f"{req} excludes {FIXED_IN[name]}, the release that fixes the reported advisories"
        )


# Name -> last release with a reported advisory. The floor must exclude it, or an app can still
# resolve it. pydantic-ai-slim: GHSA-xv4x-g8mx-ch56, GHSA-5pfm-2g3g-gh85 (fixed in 2.58.0).
# pydantic-ai-harness: fixed in 0.59.0.
LAST_VULNERABLE = {"pydantic-ai-slim": "2.57.0", "pydantic-ai-harness": "0.58.0"}


@pytest.mark.parametrize("name", sorted(LAST_VULNERABLE))
def test_every_requirement_excludes_the_vulnerable_release(name):
    target = canonicalize_name(name)
    matching = [req for req in _requirements() if canonicalize_name(req.name) == target]
    assert matching, f"{name} is not a declared dependency"
    for req in matching:
        assert not req.specifier.contains(LAST_VULNERABLE[name]), (
            f"{req} admits {LAST_VULNERABLE[name]}, which has reported advisories"
        )


# First setuptools release without a reported advisory (pip-audit, 2026-12-28).
SETUPTOOLS_FIXED_IN = "84.1.0"


def test_no_requirement_holds_setuptools_below_the_fixed_release():
    held = [str(req) for req in _requirements()
            if canonicalize_name(req.name) == "setuptools" and not req.specifier.contains(SETUPTOOLS_FIXED_IN)]
    assert held == []


def test_only_windows_holds_rpds_py_below_the_blocked_release():
    """Smart App Control blocks the unsigned files of rpds-py 2026.12.2, so `kirak validate` could not start."""
    held = [req for req in _requirements() if canonicalize_name(req.name) == "rpds-py"]
    assert len(held) == 1
    assert not held[0].specifier.contains("2026.12.2") and held[0].specifier.contains("2026.9.1")
    assert held[0].marker.evaluate({"sys_platform": "win32"})
    assert not any(held[0].marker.evaluate({"sys_platform": name}) for name in ("linux", "darwin", "emscripten"))


def test_razorpay_sdk_works_without_pkg_resources():
    """setuptools 81 removed pkg_resources; an SDK that needs it would bring the cap back."""
    pytest.importorskip("razorpay")
    code = (
        "import sys; sys.modules['pkg_resources'] = None; import razorpay; "
        "razorpay.Client(auth=('id', 'secret'))._get_version()"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
