# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A column rename read from a field's "renamed_from": the marker's four cases (renames.py), the
RENAME COLUMN a diff writes, and that statement applied to a real table."""
from __future__ import annotations

import copy
import sqlite3

import pytest

from kirak.cli import renames
from kirak.cli.diff import compute_diff
from kirak.cli.ddl import generate_migration_sql
from kirak.validation.models import RENAMED_FROM_CONFLICT, check_models

POSTS = {"posts": {"table": "posts", "id_type": "integer", "schema": {"title": {"type": "string", "max_length": 100}},
                   "indexes": [{"columns": ["title"]}]}}


def _renamed(old="title", new="heading", **extra):
    """POSTS with its one field renamed, the marker naming the old column."""
    models = copy.deepcopy(POSTS)
    field = models["posts"]["schema"].pop(old)
    models["posts"]["schema"][new] = {**field, "renamed_from": extra.pop("marker", old), **extra}
    models["posts"]["indexes"] = [{"columns": [new]}]
    return models


# -- reading the marker ---------------------------------------------------------------------


def test_a_string_and_a_list_both_name_old_columns():
    assert renames.old_names({"renamed_from": "title"}) == ["title"]
    assert renames.old_names({"renamed_from": ["heading", "title"]}) == ["heading", "title"]
    assert renames.old_names({"type": "string"}) == []


@pytest.mark.parametrize("marker", [{"renamed_from": 7}, {"renamed_from": None}, {"renamed_from": []}])
def test_a_marker_that_names_nothing_is_no_rename(marker):
    assert renames.old_names(marker) == []


def test_the_old_name_only_is_a_rename():
    moves, problems = renames.resolve(POSTS, _renamed())
    assert moves == {"posts": {"heading": "title"}}
    assert problems == []


def test_the_new_name_already_there_is_already_renamed():
    moves, problems = renames.resolve(_renamed(), _renamed())
    assert (moves, problems) == ({}, [])


def test_neither_name_there_is_a_plain_new_column():
    empty = {"posts": {"table": "posts", "schema": {}}}
    moves, problems = renames.resolve(empty, _renamed())
    assert (moves, problems) == ({}, [])


def test_both_names_there_is_refused():
    before = copy.deepcopy(POSTS)
    before["posts"]["schema"]["heading"] = {"type": "string"}
    moves, problems = renames.resolve(before, _renamed())
    assert moves == {}
    assert len(problems) == 1
    assert "both" in problems[0] and "posts.heading" in problems[0]


def test_a_model_the_database_does_not_have_is_created_whole():
    moves, problems = renames.resolve({}, _renamed())
    assert (moves, problems) == ({}, [])


def test_the_first_name_the_database_still_has_wins():
    # title -> heading -> headline, against a database still at title.
    models = _renamed(new="headline", marker=["heading", "title"])
    assert renames.resolve(POSTS, models)[0] == {"posts": {"headline": "title"}}
    midway = _renamed(new="heading")
    assert renames.resolve(midway, models)[0] == {"posts": {"headline": "heading"}}


# -- the rewritten baseline ----------------------------------------------------------------


def test_the_baseline_carries_the_column_and_its_indexes():
    baseline = renames.applied(POSTS, {"posts": {"heading": "title"}})
    assert set(baseline["posts"]["schema"]) == {"heading"}
    assert baseline["posts"]["indexes"] == [{"columns": ["heading"]}]
    assert set(POSTS["posts"]["schema"]) == {"title"}, "the caller's models are untouched"


def test_stripping_leaves_the_field_otherwise_as_it_was():
    stripped = renames.stripped(_renamed())
    assert stripped["posts"]["schema"]["heading"] == {"type": "string", "max_length": 100}
    assert "renamed_from" in _renamed()["posts"]["schema"]["heading"], "the caller's models are untouched"


# -- the SQL -------------------------------------------------------------------------------


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "postgresql"])
def test_a_rename_is_one_statement_and_no_drop(dialect):
    statements, notes = compute_diff(POSTS, _renamed(), dialect)
    assert statements == ['ALTER TABLE "posts" RENAME COLUMN "title" TO "heading";'
                          if dialect != "mysql" else
                          "ALTER TABLE `posts` RENAME COLUMN `title` TO `heading`;"]
    assert any("RENAMED FIELD: posts.title -> heading" in note for note in notes)


def test_a_renamed_unique_moves_its_index_on_mysql_and_its_constraint_on_postgresql():
    before = copy.deepcopy(POSTS)
    before["posts"]["schema"]["title"]["unique"] = True
    after = _renamed(unique=True)
    assert compute_diff(before, after, "mysql")[0][1] == "ALTER TABLE `posts` RENAME INDEX `title` TO `heading`;"
    assert compute_diff(before, after, "postgresql")[0][1] == (
        'ALTER TABLE "posts" RENAME CONSTRAINT "posts_title_key" TO "posts_heading_key";')
    # SQLite rewrites the unnamed UNIQUE of CREATE TABLE itself.
    assert len(compute_diff(before, after, "sqlite")[0]) == 1


def test_without_the_marker_a_rename_is_still_a_drop_and_an_add():
    plain = copy.deepcopy(POSTS)
    plain["posts"]["schema"] = {"heading": {"type": "string", "max_length": 100}}
    plain["posts"]["indexes"] = [{"columns": ["heading"]}]
    statements, _ = compute_diff(POSTS, plain, "sqlite")
    assert any("ADD COLUMN" in s for s in statements)
    assert any("DROP COLUMN" in s and s.lstrip().startswith("--") for s in statements)


# -- applied ---------------------------------------------------------------------------------


def test_a_rename_applies_to_a_real_sqlite_table_with_its_rows_and_index():
    connection = sqlite3.connect(":memory:")
    connection.executescript(generate_migration_sql(POSTS)["sqlite"])
    connection.execute('INSERT INTO "posts" ("title") VALUES (\'kept\')')
    statements, _ = compute_diff(POSTS, _renamed(), "sqlite")
    connection.executescript("\n".join(statements))
    assert connection.execute('SELECT "heading" FROM "posts"').fetchall() == [("kept",)]
    indexed = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'posts'").fetchall()
    assert indexed, "the model's index survives the rename"


# -- validation ----------------------------------------------------------------------------


def _codes(models):
    return [p.code for p in check_models(models, extra=True)]


def test_a_marker_naming_a_declared_field_is_a_problem():
    models = _renamed()
    models["posts"]["schema"]["title"] = {"type": "string"}
    assert RENAMED_FROM_CONFLICT in _codes(models)


def test_two_fields_renamed_from_one_column_is_a_problem():
    models = _renamed()
    models["posts"]["schema"]["subject"] = {"type": "string", "renamed_from": "title"}
    assert RENAMED_FROM_CONFLICT in _codes(models)


def test_a_marker_naming_an_implicit_column_is_a_problem():
    assert RENAMED_FROM_CONFLICT in _codes(_renamed(marker="created_at"))


def test_a_plain_rename_passes_validation():
    assert RENAMED_FROM_CONFLICT not in _codes(_renamed())
