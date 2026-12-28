# SPDX-License-Identifier: Apache-2.0
"""A non-editable install must contain every data file the package reads at runtime.

Editable installs and the test suite read files from the source tree, so a file missing
from [tool.setuptools.package-data] only shows up once kirak is pip-installed (e.g. in a
Docker image). Building a wheel catches it here.
"""

import fnmatch
import importlib.util
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = REPO_ROOT / "kirak"

# What pyproject.toml builds from, besides kirak/ (readme and license-files).
_BUILD_FILES = ["pyproject.toml", "README.md", "LICENSE.md", "NOTICE"]

# Documentation next to the code; not read at runtime.
_NOT_SHIPPED_SUFFIXES = {".py", ".pyc", ".md"}


def _data_files():
    for path in sorted(PACKAGE.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix in _NOT_SHIPPED_SUFFIXES:
            continue
        yield path.relative_to(REPO_ROOT).as_posix()


@pytest.fixture(scope="module")
def wheel_contents(tmp_path_factory):
    # Built from a copy: an in-tree build writes build/lib, which keeps deleted modules and
    # would ship them in every later in-tree build.
    tree = tmp_path_factory.mktemp("tree")
    for name in _BUILD_FILES:
        shutil.copy2(REPO_ROOT / name, tree / name)
    shutil.copytree(PACKAGE, tree / "kirak", ignore=shutil.ignore_patterns("__pycache__"))
    out = tmp_path_factory.mktemp("wheel")
    build = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(tree), "--no-deps",
         "--no-build-isolation", "-q", "-w", str(out)],
        capture_output=True, text=True,
    )
    if build.returncode != 0:
        pytest.skip(f"cannot build a wheel here: {build.stderr.strip()[-300:]}")
    wheel = next(out.glob("kirak-*.whl"))
    return set(zipfile.ZipFile(wheel).namelist())


def test_every_data_file_is_in_the_wheel(wheel_contents):
    missing = [name for name in _data_files() if name not in wheel_contents]
    assert missing == [], f"add these to [tool.setuptools.package-data] in pyproject.toml: {missing}"


def test_every_package_data_pattern_matches_a_source_file():
    # A pattern left behind after its files are deleted ships whatever stale build
    # output (e.g. a __pycache__ .pyc) is still in a working tree, and nothing else uses it.
    tomllib = pytest.importorskip("tomllib")
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = config["tool"]["setuptools"]["package-data"]["kirak"]
    names = [name[len("kirak/"):] for name in _data_files()]
    # fnmatch's "*" crosses "/", so "**/" only needs to be optional ("templates/a.html").
    dead = [p for p in patterns
            if not any(fnmatch.fnmatch(n, p) or fnmatch.fnmatch(n, p.replace("**/", "")) for n in names)]
    assert dead == [], f"remove these from [tool.setuptools.package-data] in pyproject.toml: {dead}"


def _check_wheel():
    spec = importlib.util.spec_from_file_location("check_wheel", REPO_ROOT / "scripts" / "check_wheel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_wheel_ships_exactly_the_modules_in_kirak(wheel_contents):
    # The package config ships every module in kirak/ and nothing else. The wheel is
    # built from a clean copy; scripts/check_wheel.py guards real builds against a stale build/lib.
    shipped = {n for n in wheel_contents if n.startswith("kirak/") and n.endswith(".py")}
    source = _check_wheel().source_modules(REPO_ROOT)
    assert sorted(shipped - source) == []
    assert sorted(source - shipped) == []


def test_check_wheel_reports_a_module_with_no_source_file(tmp_path):
    check = _check_wheel()
    (tmp_path / "kirak" / "core").mkdir(parents=True)
    (tmp_path / "kirak" / "__init__.py").write_text("")
    (tmp_path / "kirak" / "core" / "app.py").write_text("")
    wheel = tmp_path / "kirak-0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in ("kirak/__init__.py", "kirak/core/app.py", "kirak/config/base.py", "kirak/py.typed"):
            archive.writestr(name, "")
    assert check.problems(wheel, tmp_path) == ["kirak/config/base.py: in the wheel, not in kirak/ (stale build/lib?)"]
    assert check.main([str(wheel)]) == 1


def test_the_check_sees_the_known_data_files():
    names = set(_data_files())
    assert {"kirak/ai/ai_models.json", "kirak/auth/templates/forgot_password.html", "kirak/py.typed"} <= names
