# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A plain `pip install kirak` must be able to start an app: every package the always-loaded
code imports has to be a base dependency, not only an extra."""
import re
from pathlib import Path

import pytest

tomllib = pytest.importorskip("tomllib")

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _base_dependency_names():
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    return {re.split(r"[\[<>=!~ ;]", dep, maxsplit=1)[0].lower() for dep in project["dependencies"]}


def test_jinja2_is_a_base_dependency():
    # kirak.auth renders its verify-email and reset-password pages with Jinja2Templates, and auth
    # is loaded by every app; it used to be declared only by the notification extras.
    assert "jinja2" in _base_dependency_names()


def test_pyotp_is_a_base_dependency():
    # Auth always mounts the MFA routes, so an app installed without pyotp answered 500
    # on setup-mfa; it used to be declared only by the mfa extra.
    assert "pyotp" in _base_dependency_names()


def _extra_packages(requirements):
    names = set()
    for requirement in requirements:
        match = re.match(r"\s*([A-Za-z0-9._-]+)\s*(?:\[([^\]]*)\])?", requirement)
        name = match.group(1).lower().replace("_", "-")
        names.add(name)
        names.update(f"{name}[{e.strip()}]" for e in (match.group(2) or "").split(",") if e.strip())
    return names


def test_all_extra_covers_every_extra():
    # The bundles are flattened package lists (kirak.catalog.assemble.covered_extras reads them
    # by package name), so a new extra is easy to leave out of `all`. The database drivers are
    # in it too: `kirak[all]` must start the project `kirak new` writes, whatever its engine.
    extras = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    in_all = _extra_packages(extras["all"])
    excluded = {"all", "dev", "docs"}
    missing = {
        extra: sorted(_extra_packages(requirements) - in_all)
        for extra, requirements in extras.items()
        if extra not in excluded and not _extra_packages(requirements) <= in_all
    }
    assert missing == {}
