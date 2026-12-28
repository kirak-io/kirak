# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""`kirak migration-table`: the kirak_migrations table a deploy target creates, as JSON."""
import json

from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.runner import tracking_table_sql

runner = CliRunner()

def test_table_sql_is_kirak_migrations_for_the_dialect():
    result = runner.invoke(_app, ["migration-table", "--dialect", "sqlite", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["data"]["sql"] == tracking_table_sql("sqlite")


def test_table_rejects_an_unknown_dialect():
    result = runner.invoke(_app, ["migration-table", "--dialect", "oracle", "--json"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["problems"][0]["code"] == "bad_argument"
