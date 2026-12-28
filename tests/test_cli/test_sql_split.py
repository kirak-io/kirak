# SPDX-License-Identifier: Apache-2.0
"""Splitting a migration block into statements: a ";" inside a string, a comment, a dollar quote or
a trigger, procedure or function body does not end the statement."""
import sqlite3

import pytest

from kirak.cli.sql_split import split_statements


def test_plain_statements_and_comment_only_pieces():
    sql = "-- header\nCREATE TABLE a (id INT);\n\n-- just a note\n;\nCREATE TABLE b (id INT)"
    assert split_statements(sql, "sqlite") == ["-- header\nCREATE TABLE a (id INT)", "CREATE TABLE b (id INT)"]


@pytest.mark.parametrize("dialect", ["mysql", "postgresql", "sqlite"])
@pytest.mark.parametrize("statement", [
    "INSERT INTO t (s) VALUES ('a;b')",
    "INSERT INTO t (s) VALUES ('it''s; fine')",
    "INSERT INTO t (s) VALUES ('-- not a comment;')",
    "UPDATE t SET s = 1 /* a; comment */ WHERE id = 2",
    "UPDATE t SET s = 1 -- a; comment\nWHERE id = 2",
])
def test_a_semicolon_in_a_string_or_comment_is_kept(dialect, statement):
    assert split_statements(f"{statement};\nSELECT 1;", dialect) == [statement, "SELECT 1"]


def test_quoted_names_keep_their_semicolons():
    assert split_statements('CREATE TABLE "a;b" (x INT); SELECT 1', "postgresql") == ['CREATE TABLE "a;b" (x INT)',
                                                                                     "SELECT 1"]
    assert split_statements("CREATE TABLE `a;b` (x INT); SELECT 1", "mysql") == ["CREATE TABLE `a;b` (x INT)",
                                                                                "SELECT 1"]


def test_backslash_escapes_follow_the_dialect():
    # MySQL escapes the quote; PostgreSQL's standard string ends at it, and its E'' string escapes it.
    assert split_statements(r"SELECT 'it\'s;'; SELECT 2", "mysql") == [r"SELECT 'it\'s;'", "SELECT 2"]
    assert split_statements(r"SELECT 'C:\'; SELECT 2", "postgresql") == [r"SELECT 'C:\'", "SELECT 2"]
    assert split_statements(r"SELECT E'it\'s;'; SELECT 2", "postgresql") == [r"SELECT E'it\'s;'", "SELECT 2"]


def test_hash_is_a_comment_on_mysql_only():
    assert split_statements("SELECT 1 # a; comment\n; SELECT 2", "mysql") == ["SELECT 1 # a; comment", "SELECT 2"]
    assert split_statements("SELECT 5 # 3; SELECT 2", "postgresql") == ["SELECT 5 # 3", "SELECT 2"]


def test_postgresql_dollar_quotes():
    function = ("CREATE FUNCTION touch() RETURNS trigger AS $fn$\nBEGIN\n  NEW.updated_at = now();\n"
                "  RAISE NOTICE $$a; b$$;\n  RETURN NEW;\nEND;\n$fn$ LANGUAGE plpgsql")
    do_block = "DO $$ BEGIN EXECUTE 'UPDATE t SET n = 1'; END $$"
    sql = f"{function};\n{do_block};\nSELECT $1, a$b FROM t"
    assert split_statements(sql, "postgresql") == [function, do_block, "SELECT $1, a$b FROM t"]


def test_postgresql_nested_block_comments():
    assert split_statements("SELECT 1 /* a /* b; */ c; */; SELECT 2", "postgresql") == [
        "SELECT 1 /* a /* b; */ c; */", "SELECT 2"]


def test_postgresql_begin_atomic_body():
    function = "CREATE FUNCTION one() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1; SELECT 2; END"
    assert split_statements(f"{function}; SELECT 3;", "postgresql") == [function, "SELECT 3"]


def test_sqlite_trigger_body():
    trigger = ("CREATE TEMP TRIGGER IF NOT EXISTS log_post AFTER INSERT ON posts\nBEGIN\n"
               "  INSERT INTO log (kind) VALUES (CASE WHEN NEW.id > 0 THEN 'new' ELSE 'odd' END);\n"
               "  UPDATE counts SET n = n + 1;\nEND")
    assert split_statements(f"{trigger};\nSELECT 1;", "sqlite") == [trigger, "SELECT 1"]


def test_mysql_procedure_with_compound_statements():
    procedure = ("CREATE DEFINER = CURRENT_USER PROCEDURE fill()\nBEGIN\n  DECLARE i INT DEFAULT 0;\n"
                 "  WHILE i < 3 DO\n    IF i = 1 THEN SET i = i + 1; END IF;\n    SET i = i + 1;\n"
                 "  END WHILE;\n  CASE i WHEN 3 THEN SELECT 1; ELSE SELECT 2; END CASE;\n"
                 "  inner_block: BEGIN SELECT IF(i > 0, 'a', 'b'); END inner_block;\nEND")
    assert split_statements(f"{procedure};\nSELECT 1;", "mysql") == [procedure, "SELECT 1"]


def test_transaction_control_is_its_own_statement():
    # A later check refuses these, so they must arrive whole, not swallowed into a block.
    assert split_statements("BEGIN; UPDATE t SET n = 1; COMMIT;", "sqlite") == ["BEGIN", "UPDATE t SET n = 1",
                                                                              "COMMIT"]


def test_a_table_with_routine_words_as_columns_is_not_a_routine():
    sql = "CREATE TABLE events (event TEXT, trigger_name TEXT); SELECT CASE WHEN 1 THEN 2 END; SELECT 3"
    assert split_statements(sql, "mysql") == ["CREATE TABLE events (event TEXT, trigger_name TEXT)",
                                              "SELECT CASE WHEN 1 THEN 2 END", "SELECT 3"]


@pytest.mark.parametrize("sql, dialect, what", [
    ("SELECT 'open", "sqlite", "'"),
    ('SELECT "open', "postgresql", '"'),
    ("SELECT 1 /* open", "mysql", "/*"),
    ("SELECT $x$ open", "postgresql", "$x$"),
])
def test_an_unclosed_quote_or_comment_is_refused(sql, dialect, what):
    with pytest.raises(ValueError, match="never closed") as info:
        split_statements(sql, dialect)
    assert what in str(info.value)


def test_a_sqlite_trigger_runs_whole(tmp_path):
    sql = ("CREATE TABLE posts (id INTEGER PRIMARY KEY, title TEXT);\nCREATE TABLE counts (n INTEGER);\n"
           "INSERT INTO counts (n) VALUES (0);\n"
           "CREATE TRIGGER count_posts AFTER INSERT ON posts BEGIN UPDATE counts SET n = n + 1; END;\n"
           "INSERT INTO posts (title) VALUES ('a;b');")
    with sqlite3.connect(tmp_path / "t.db") as conn:
        for statement in split_statements(sql, "sqlite"):
            conn.execute(statement)
        assert conn.execute("SELECT n FROM counts").fetchone() == (1,)
        assert conn.execute("SELECT title FROM posts").fetchone() == ("a;b",)


@pytest.mark.parametrize("statement, dialect, word", [
    ("commit", "sqlite", "COMMIT"),
    ("-- why\n/* more */ Begin Transaction", "postgresql", "BEGIN"),
    ("# mysql note\nSTART TRANSACTION", "mysql", "START"),
    ("/* a /* nested */ */ END", "postgresql", "END"),
    ("-- only a comment", "sqlite", ""),
    ("(SELECT 1)", "sqlite", ""),
])
def test_leading_word_skips_comments(statement, dialect, word):
    from kirak.cli.sql_split import leading_word
    assert leading_word(statement, dialect) == word
