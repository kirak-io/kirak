# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Split a migration block into statements, the way the database reads them: a ";" ends a statement
only outside string literals, quoted identifiers, comments, PostgreSQL dollar quotes, and the
BEGIN ... END body of a trigger, procedure, function or event.

    split_statements("CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE b SET n = 1; END;", "sqlite")
    -> ["CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE b SET n = 1; END"]

Hand-written migrations (kirak db makemigrations --empty) hold such SQL, and every statement is
sent to the driver on its own, so cutting one at an inner ";" would run broken pieces.
"""

from __future__ import annotations

import re
from typing import List

# The words that may come between CREATE and the kind of object it creates.
_CREATE_MODIFIERS = {"OR", "REPLACE", "TEMP", "TEMPORARY", "DEFINER", "CURRENT_USER", "AGGREGATE",
                     "CONSTRAINT", "IF", "NOT", "EXISTS"}
# The objects whose body may hold statements of its own, between BEGIN (or CASE) and END.
_ROUTINES = {"TRIGGER", "PROCEDURE", "FUNCTION", "EVENT"}
_BLOCK_OPENERS = {"BEGIN", "CASE"}
# MySQL closes these with END IF, END LOOP, ...: that END closes no BEGIN or CASE.
_END_SUFFIXES = {"IF", "LOOP", "WHILE", "REPEAT"}
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_ANY_BLOCK_RE = re.compile(r"--\s*BEGIN:\w+", re.IGNORECASE)


def _extract_block(sql: str, dialect: str) -> str:
    """Pull the dialect-specific block from a migration file, or return the whole file
    when it has no blocks."""
    tag = dialect.upper()
    match = re.search(
        rf"--\s*BEGIN:{tag}\s*\n(.*?)--\s*END:{tag}",
        sql,
        re.DOTALL | re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()
    if _ANY_BLOCK_RE.search(sql):
        # The other blocks are another database's SQL; running the whole file would fail midway.
        raise ValueError(f"The migration has no {tag} block (-- BEGIN:{tag} ... -- END:{tag}) for this database.")
    return sql.strip()


class _Statement:
    """What the splitter knows about the statement read so far."""

    def __init__(self) -> None:
        self.has_code = False
        self.first_word = ""
        self.kind_decided = False
        self.routine = False
        self.depth = 0
        self.last_word = ""

    def word(self, word: str) -> None:
        self.has_code = True
        if not self.first_word:
            self.first_word = word
            self.kind_decided = word != "CREATE"
        elif not self.kind_decided and word not in _CREATE_MODIFIERS:
            self.kind_decided = True
            self.routine = word in _ROUTINES
        if self.routine:
            self._track_block(word)
        self.last_word = word

    def _track_block(self, word: str) -> None:
        if self.last_word == "END" and word in _END_SUFFIXES:
            self.depth += 1  # END IF, END LOOP: that END closed no BEGIN or CASE
            return
        if self.last_word == "END" and word == "CASE":
            return  # END CASE: the END already closed the CASE
        if word in _BLOCK_OPENERS:
            self.depth += 1
        elif word == "END":
            self.depth -= 1


def split_statements(sql: str, dialect: str) -> List[str]:
    """The statements of sql for dialect ("mysql", "postgresql" or "sqlite"), each stripped,
    without its ";". A piece with nothing but comments and whitespace is left out. Raises
    ValueError for a string, quoted identifier, comment or dollar quote that is never closed."""
    statements: List[str] = []
    statement = _Statement()
    start = i = 0
    while i < len(sql):
        char = sql[i]
        if sql.startswith("--", i) or (char == "#" and dialect == "mysql"):
            i = _line_end(sql, i)
            continue
        if sql.startswith("/*", i):
            i = _block_comment_end(sql, i, nested=dialect == "postgresql")
            continue
        if char in "'\"`":
            i = _quoted_end(sql, i, _backslash_escapes(sql, i, dialect))
            statement.has_code = True
            continue
        tag = _dollar_tag(sql, i, dialect)
        if tag:
            i = _dollar_quoted_end(sql, i, tag)
            statement.has_code = True
            continue
        word = _WORD_RE.match(sql, i)
        if word:
            statement.word(word.group().upper())
            i = word.end()
            continue
        if char == ";" and statement.depth <= 0:
            if statement.has_code:
                statements.append(sql[start:i].strip())
            statement = _Statement()
            start = i = i + 1
            continue
        if not char.isspace():
            statement.has_code = True
        i += 1
    if statement.has_code:
        statements.append(sql[start:].strip())
    return statements


def leading_word(statement: str, dialect: str) -> str:
    """The statement's first word, upper case, after any leading comments; "" when it has none."""
    i = 0
    while i < len(statement):
        if statement[i].isspace():
            i += 1
        elif statement.startswith("--", i) or (statement[i] == "#" and dialect == "mysql"):
            i = _line_end(statement, i)
        elif statement.startswith("/*", i):
            i = _block_comment_end(statement, i, nested=dialect == "postgresql")
        else:
            word = _WORD_RE.match(statement, i)
            return word.group().upper() if word else ""
    return ""


def _line_end(sql: str, i: int) -> int:
    end = sql.find("\n", i)
    return len(sql) if end < 0 else end + 1


def _block_comment_end(sql: str, i: int, nested: bool) -> int:
    """PostgreSQL nests block comments; MySQL and SQLite end one at the first */."""
    depth = 0
    while i < len(sql):
        if sql.startswith("/*", i):
            depth = depth + 1 if nested or depth == 0 else depth
            i += 2
        elif sql.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise ValueError("A /* comment in the migration is never closed with */.")


def _backslash_escapes(sql: str, i: int, dialect: str) -> bool:
    """MySQL escapes with a backslash in both kinds of string (its default SQL mode); PostgreSQL
    only in an E'...' string. A doubled quote escapes everywhere."""
    if sql[i] == "`":
        return False
    if dialect == "mysql":
        return True
    if dialect != "postgresql" or sql[i] != "'" or i == 0 or sql[i - 1] not in "Ee":
        return False
    return i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$")


def _quoted_end(sql: str, i: int, backslash: bool) -> int:
    quote = sql[i]
    i += 1
    while i < len(sql):
        if backslash and sql[i] == "\\":
            i += 2
            continue
        if sql[i] == quote:
            if sql.startswith(quote * 2, i):
                i += 2
                continue
            return i + 1
        i += 1
    raise ValueError(f"A {quote} in the migration is never closed: a string or a quoted name is cut off.")


def _dollar_tag(sql: str, i: int, dialect: str) -> str:
    """The $tag$ (or $$) that opens a PostgreSQL dollar-quoted string at i, or "". $1 is a
    parameter, and a $ inside a name (a$b) opens nothing."""
    if dialect != "postgresql" or sql[i] != "$":
        return ""
    if i > 0 and (sql[i - 1].isalnum() or sql[i - 1] in "_$"):
        return ""
    match = _DOLLAR_TAG_RE.match(sql, i)
    return match.group() if match else ""


def _dollar_quoted_end(sql: str, i: int, tag: str) -> int:
    end = sql.find(tag, i + len(tag))
    if end < 0:
        raise ValueError(f"The dollar quote {tag} in the migration is never closed.")
    return end + len(tag)
