# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The published files carry no internal ticket ids, plan step ids or pointers to internal files.
A comment says why the code is as it is, in words a reader outside the team can follow."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = ("kirak", "tests", "examples", "scripts", "docs", ".github")
SUFFIXES = {".py", ".md", ".json", ".yml", ".yaml", ".toml", ".html", ".js", ".sql"}
NOT_PUBLISHED = {"CLAUDE.md"}

# Product names with the shape of a plan step id
PRODUCTS = r"(?!(?:S3|R2|B2|D1)\b)"
STEP = PRODUCTS + r"[A-Z]\d{1,2}"
PATTERNS = {
    "ticket id": r"\b(?:LT|DT|SM|KS|GP|GAP|OPS|MCP|AG|DF|CK|DEC|RLS|OD|B)-(?:P\d-)?\d{1,3}\b|\bUUID7-IDS\b",
    "ticket id in a test name": r"\bdef test_(?:dt|lt|sm|ks|gp)_?\d+_",
    "step id": rf"\({STEP}(?:, {STEP})*\)|(?:#|\"\"\") ?{STEP}: ",
    "task or finding number": r"(?i)\((?:task|finding|audit) \w?\d+(?:\.\d+)?\)|# task \d+:",
    "internal file": r"internal\.md/|\b[\w-]+-(?:PLAN|REDESIGN|DESIGN)\.md|\bbuild-plan\b|(?<!-)\bkirak-studio\b",
    "dated decision": r"(?i)\bdecided 20\d\d-",
    "release to-do": r"(?i)\bbefore a release\b",
}


def _published_files():
    candidates = [file for file in ROOT.iterdir() if file.name not in NOT_PUBLISHED]
    for folder in FOLDERS:
        candidates.extend((ROOT / folder).rglob("*"))
    for file in candidates:
        if file.suffix in SUFFIXES and file.is_file() and file != Path(__file__).resolve():
            yield file


@pytest.fixture(scope="module")
def published_texts():
    return [(file, file.read_text(encoding="utf-8")) for file in _published_files()]


def _show(file, text, match):
    number = text.count("\n", 0, match.start()) + 1
    return f"{file.relative_to(ROOT).as_posix()}:{number}: {match.group()}"


@pytest.mark.parametrize("name", PATTERNS)
def test_published_files_have_no_internal_notes(published_texts, name):
    pattern = re.compile(PATTERNS[name])
    found = [_show(file, text, match) for file, text in published_texts for match in pattern.finditer(text)]

    if found:
        pytest.fail(f"{name}: say it in words instead\n" + "\n".join(found), pytrace=False)


@pytest.mark.parametrize("name, line", [
    ("ticket id", "# refused (LT-61)"),
    ("ticket id in a test name", "def test_dt_282_the_bundle():"),
    ("step id", "# Ctrl+C at a question (D18)"),
    ("step id", "# G8: only deploys without a login"),
    ("task or finding number", "# task 11: detect the operation"),
    ("internal file", "see AWS-CLIENT-PLAN.md"),
    ("dated decision", "no Redis (decided 2026-10-24)"),
    ("ticket id", "the CLI never buys (OD-P2-6)"),
    ("release to-do", "check the scopes before a release"),
])
def test_the_patterns_catch_each_kind_of_note(name, line):
    assert re.search(PATTERNS[name], line)


def test_product_names_are_not_step_ids():
    assert not re.search(PATTERNS["step id"], "stored in the cloud (S3), on Workers (D1)")
