# SPDX-License-Identifier: Apache-2.0
"""`kirak --version` / `-V`."""

import click
import pytest

from kirak.__version__ import __version__
from tests.test_cli.leak_harness import run_cli


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_prints_the_version_and_exits(flag, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # works outside a project
    result = run_cli([flag])
    assert (result.exit_code, result.stdout) == (0, f"kirak {__version__}\n")


def test_help_lists_it_and_commands_still_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Rich colours help on GitHub Actions, which splits "--version".
    assert "--version" in click.unstyle(run_cli(["--help"]).stdout)
    assert run_cli(["schema", "--print", "agent"]).exit_code == 0
