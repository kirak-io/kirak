# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Problem -- one finding reported by a facts command (`kirak info`, `kirak validate`, ...).

Commands return every problem at once instead of raising on the first. `code` is stable
and part of the public contract, so agents and tools branch on it; `message` is for people.
`hint` is more text for people (not a contract); `next` is the command to run next (a contract).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, Iterable

ERROR = "error"
WARNING = "warning"


@dataclass(frozen=True)
class Problem:
    severity: str        # ERROR or WARNING
    code: str            # stable: snake_case, or UPPER_CASE for deploy and Studio codes
    message: str
    file: str = ""       # file the problem is in, relative to the project root
    path: str = ""       # dotted JSON path inside that file
    hint: str = ""       # what to do, for people; wording may change
    next: str = ""       # the command to run next, e.g. "kirak login --wait"

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        # Additive: an envelope without them reads as before
        for key in ("hint", "next"):
            if not data[key]:
                del data[key]
        return data


def has_errors(problems: Iterable[Problem]) -> bool:
    return any(p.severity == ERROR for p in problems)


def error(code: str, message: str, file: str = "", path: str = "", hint: str = "", next: str = "") -> Problem:
    return Problem(ERROR, code, message, file, path, hint, next)


def warning(code: str, message: str, file: str = "", path: str = "", hint: str = "", next: str = "") -> Problem:
    return Problem(WARNING, code, message, file, path, hint, next)


class UsageError(Exception):
    """The command cannot run as asked (unknown name, not a project, ...): exit code 2."""

    def __init__(self, code: str, message: str, hint: str = "", next: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.next = next


class CommandError(Exception):
    """The command ran and failed (not logged in, a service refused, ...): one error problem with
    this code, exit code 1."""

    def __init__(self, code: str, message: str = "", hint: str = "", next: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.hint = hint
        self.next = next
