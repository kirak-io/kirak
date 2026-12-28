# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import json
from pathlib import Path


def format_json(text: str) -> str:
    data = json.loads(text)
    raw = json.dumps(data, indent=2, ensure_ascii=True)
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [line.rstrip() for line in lines]
    result = "\n".join(lines)
    if not result.endswith("\n"):
        result += "\n"
    return result


def is_canonical(text: str) -> bool:
    try:
        return format_json(text) == text
    except json.JSONDecodeError:
        return False


def format_file(path: Path) -> bool:
    original = path.read_text(encoding="utf-8")
    formatted = format_json(original)
    if original == formatted:
        return False
    path.write_text(formatted, encoding="utf-8")
    return True


def check_file(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    return is_canonical(text)
