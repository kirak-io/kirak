# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The 400 message for a write the database refused: each database's unique-violation
text names the field; anything else gets the generic constraint message."""
import pytest

from kirak.core.database.exceptions import IntegrityError
from kirak.core.utils.validators import CONSTRAINT_MESSAGE, constraint_violation_message, unique_key_message

MODEL = {"schema": {"email": {"type": "string", "unique": True, "label": "Email"},
                    "name": {"type": "string"}}}
DATA = {"email": "a@x.io", "name": "A"}
NAMED = "Validation failed for Email: Email 'a@x.io' already exists"


class _AsyncpgError(Exception):
    detail = "Key (email)=(a@x.io) already exists."


def _wrapped(original):
    return IntegrityError(str(original), original)


@pytest.mark.parametrize("original", [
    _AsyncpgError('duplicate key value violates unique constraint "members_email_key"'),
    Exception("(1062, \"Duplicate entry 'a@x.io' for key 'members.email'\")"),
    Exception("(1062, \"Duplicate entry 'a@x.io' for key 'email'\")"),
    Exception("UNIQUE constraint failed: members.email"),
], ids=["postgres", "mysql8", "mysql57", "sqlite"])
def test_a_unique_field_is_named(original):
    assert constraint_violation_message(MODEL, "members", _wrapped(original), DATA) == NAMED


@pytest.mark.parametrize("original", [
    Exception("UNIQUE constraint failed: members.email, members.name"),  # a composite index
    Exception("FOREIGN KEY constraint failed"),
    Exception("UNIQUE constraint failed: members.name"),  # not declared unique in the model
])
def test_anything_else_is_the_generic_message(original):
    assert constraint_violation_message(MODEL, "members", _wrapped(original), DATA) == CONSTRAINT_MESSAGE


def test_a_field_the_write_did_not_set_is_not_named():
    error = _wrapped(Exception("UNIQUE constraint failed: members.email"))
    assert constraint_violation_message(MODEL, "members", error, {"name": "A"}) == CONSTRAINT_MESSAGE


# A composite unique index: the message names its columns, the tenant column left out.
TEAMS = {
    "schema": {"company_id": {"type": "integer", "label": "Company"},
               "name": {"type": "string", "label": "Name"},
               "code": {"type": "string"}},
    "indexes": [{"columns": ["company_id", "name"], "unique": True},
                {"columns": ["company_id", "name", "code"], "unique": True},
                {"columns": ["company_id"]}],
}
TENANT_TEAMS = {**TEAMS, "tenant": "company_id"}
TEAM = {"company_id": 7, "name": "Ops", "code": "OP"}


class _AsyncpgPairError(Exception):
    detail = "Key (company_id, name)=(7, Ops) already exists."


class _AsyncpgTripleError(Exception):
    detail = "Key (company_id, name, code)=(7, Ops, OP) already exists."


PAIR_ERRORS = [
    _AsyncpgPairError('duplicate key value violates unique constraint "uq_teams_company_id_name"'),
    Exception("UNIQUE constraint failed: teams.company_id, teams.name"),
    Exception("(1062, \"Duplicate entry '7-Ops' for key 'teams.uq_teams_company_id_name'\")"),
    Exception("(1062, \"Duplicate entry '7-Ops' for key 'uq_teams_company_id_name'\")"),
]
PAIR_IDS = ["postgres", "sqlite", "mysql8", "mysql57"]
TRIPLE_ERRORS = [
    _AsyncpgTripleError('duplicate key value violates unique constraint "uq_teams_company_id_name_code"'),
    Exception("UNIQUE constraint failed: teams.company_id, teams.name, teams.code"),
    Exception("(1062, \"Duplicate entry '7-Ops-OP' for key 'teams.uq_teams_company_id_name_code'\")"),
]
TRIPLE_IDS = ["postgres", "sqlite", "mysql8"]


@pytest.mark.parametrize("original", PAIR_ERRORS, ids=PAIR_IDS)
def test_a_composite_index_names_all_its_columns_without_a_tenant(original):
    assert constraint_violation_message(TEAMS, "teams", _wrapped(original), TEAM) == (
        "Validation failed for Company, Name: the combination Company '7', Name 'Ops' already exists")


@pytest.mark.parametrize("original", PAIR_ERRORS, ids=PAIR_IDS)
def test_a_composite_index_leaves_out_the_tenant_column(original):
    assert constraint_violation_message(TENANT_TEAMS, "teams", _wrapped(original), TEAM) == (
        "Validation failed for Name: Name 'Ops' already exists")


@pytest.mark.parametrize("original", TRIPLE_ERRORS, ids=TRIPLE_IDS)
def test_several_non_tenant_columns_are_named_as_a_combination(original):
    """The longest index-name match wins on MySQL: (company_id, name, code), not (..., name)."""
    assert constraint_violation_message(TENANT_TEAMS, "teams", _wrapped(original), TEAM) == (
        "Validation failed for Name, code: the combination Name 'Ops', code 'OP' already exists")


def test_a_tenant_column_alone_in_a_key_is_named():
    model = {"schema": {"company_id": {"type": "integer", "unique": True, "label": "Company"}},
             "tenant": "company_id"}
    error = _wrapped(Exception("UNIQUE constraint failed: settings.company_id"))
    assert constraint_violation_message(model, "settings", error, {"company_id": 7}) == (
        "Validation failed for Company: Company '7' already exists")


def test_a_tenant_key_that_is_not_a_column_name_leaves_every_column():
    model = {**TEAMS, "tenant": {"self": True}}
    error = _wrapped(Exception("UNIQUE constraint failed: teams.company_id, teams.name"))
    assert constraint_violation_message(model, "teams", error, TEAM) == (
        "Validation failed for Company, Name: the combination Company '7', Name 'Ops' already exists")


def test_a_named_column_the_write_did_not_set_gives_the_generic_message():
    error = _wrapped(Exception("UNIQUE constraint failed: teams.company_id, teams.name"))
    assert constraint_violation_message(TENANT_TEAMS, "teams", error, {"company_id": 7}) == CONSTRAINT_MESSAGE


def test_the_tenant_column_need_not_be_in_the_data():
    """An update that renames a row sends only the name; the tenant column is the row's own."""
    error = _wrapped(Exception("UNIQUE constraint failed: teams.company_id, teams.name"))
    assert constraint_violation_message(TENANT_TEAMS, "teams", error, {"name": "Ops"}) == (
        "Validation failed for Name: Name 'Ops' already exists")


@pytest.mark.parametrize("original", [
    Exception("UNIQUE constraint failed: teams.name, teams.code"),  # no such unique index
    Exception("(1062, \"Duplicate entry '7' for key 'idx_teams_company_id'\")"),  # not unique
    Exception("(1062, \"Duplicate entry '7-x' for key 'uq_teams_company_id_other'\")"),
], ids=["sqlite-undeclared", "mysql-plain-index", "mysql-unknown-index"])
def test_an_undeclared_key_is_the_generic_message(original):
    assert constraint_violation_message(TENANT_TEAMS, "teams", _wrapped(original), TEAM) == CONSTRAINT_MESSAGE


def test_a_unique_field_added_later_is_named_on_mysql():
    """kirak.cli.diff adds a unique field to an existing table as the index uq_<table>_<field>."""
    error = _wrapped(Exception("(1062, \"Duplicate entry 'a@x.io' for key 'members.uq_members_email'\")"))
    assert constraint_violation_message(MODEL, "members", error, DATA) == NAMED


def test_a_mysql_index_name_is_matched_with_the_table_name():
    """uq_teams_name_code is the index on (code) of table teams_name, not the index on
    (name, code) of a table teams: only the whole name, table included, identifies it."""
    model = {"schema": {"name": {"type": "string"}, "code": {"type": "string"}},
             "indexes": [{"columns": ["code"], "unique": True}, {"columns": ["name", "code"], "unique": True}]}
    error = _wrapped(Exception("(1062, \"Duplicate entry 'OP' for key 'teams_name.uq_teams_name_code'\")"))
    assert constraint_violation_message(model, "teams_name", error, TEAM) == (
        "Validation failed for code: code 'OP' already exists")


def test_an_index_of_another_table_name_is_the_generic_message():
    error = _wrapped(Exception("(1062, \"Duplicate entry '7-Ops' for key 'uq_old_teams_company_id_name'\")"))
    assert constraint_violation_message(TEAMS, "teams", error, TEAM) == CONSTRAINT_MESSAGE


def test_a_key_message_takes_the_columns_in_any_order():
    """Upsert names its conflict columns in the order of the data, not of the index."""
    assert unique_key_message(TENANT_TEAMS, ["name", "company_id"], TEAM) == (
        "Validation failed for Name: Name 'Ops' already exists")
    assert unique_key_message(TEAMS, ["name"], TEAM) is None
