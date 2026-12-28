# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The questions `kirak deploy` asks in a terminal (numbered prompts in the shared
labels, no arrow keys). The engine calls a Prompter where a person must choose; with none (a script, --json,
the MCP tool) it stops with the choice in data.needs instead. An empty answer cancels. None asks
where an app runs: that is chosen in Kirak Studio.

    hint   Which instance should this deploy go to?
           1) production    Essential, https://my-app.kirak.dev
           2) staging       Elastic, Draft
           3) New instance  deploy this app to one more instance
    Choose 1-3 (Enter to cancel):
    ok     staging
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kirak.cli import output
from kirak.cli.deploy import instances, placement

NEW_INSTANCE = "new"  # choose_instance(): the user wants a new instance, not one of the project's
Entry = Tuple[str, str]  # (name, detail) of one line of a menu
Ask = Callable[[str], str]  # the line typed at a prompt
Show = Callable[[Any], None]  # print a Rich renderable where the prompts go (stderr)
class Cancelled(Exception):
    """The user cancelled at a question: nothing is deployed."""


class Prompter:
    """Numbered prompts: `ask` reads a line (Ctrl+C raises KeyboardInterrupt), `show` prints a renderable."""

    def __init__(self, ask: Ask, show: Show) -> None:
        self.ask = ask
        self.show = show

    def number(self, question: str, entries: Sequence[Entry]) -> int:
        """The index of the entry chosen."""
        width = max(len(name) for name, _ in entries)
        rows: List[output.Row] = [(output.HINT_LABEL, question, "")]
        for index, (name, detail) in enumerate(entries, start=1):
            rows.append(("", f"{index}) {name.ljust(width)}  {detail}".rstrip(), ""))
        self.show(output.Gutter(rows))
        count = len(entries)
        while True:
            answer = self.ask(f"Choose 1-{count} (Enter to cancel)").strip()
            if not answer:
                raise Cancelled()
            if answer.isdigit() and 1 <= int(answer) <= count:
                self.show(output.ok(entries[int(answer) - 1][0]))
                return int(answer) - 1
            self.show(output.warn(f"Enter a number from 1 to {count}."))

    # ----- Which instance

    def choose_instance(self, rows: List[Dict[str, Any]]) -> str:
        """The id of the instance a deploy goes to, or NEW_INSTANCE."""
        entries = [(row["name"] or row["id"], _instance_detail(row)) for row in rows]
        entries.append(("New instance", "deploy this app to one more instance"))
        index = self.number("Which instance should this deploy go to?", entries)
        return rows[index]["id"] if index < len(rows) else NEW_INSTANCE

    def name_instance(self) -> str:
        """The new instance's name: a label only, its address comes from kirak.json's title."""
        name = self.ask("Name of the new instance, for example staging (Enter to cancel)").strip()
        if not name:
            raise Cancelled()
        return name

    # ----- Questions after the upload

    def confirm_data_loss(self, drops: List[str]) -> bool:
        """Keep the data is first; only the second entry deletes it."""
        self.show(output.warn("This update permanently deletes data from your live database:",
                              *(str(drop) for drop in drops)))
        entries = [("Keep the data (recommended)", "your live app and its data are unchanged"),
                   ("Delete the data and deploy", "cannot be undone")]
        return self.number("Deploy anyway?", entries) == 1

    def replace_studio_changes(self, pull: str, pr_url: Optional[str]) -> bool:
        """True to overwrite Studio's changes with this code; False to get them first."""
        self.show(output.warn("Studio has newer changes that this code does not include."))
        get = (f"Review the changes ({pr_url}), then {pull} and deploy again" if pr_url
               else f"{pull}, then deploy again")
        entries = [("Get them", get), ("Replace them with this code", "Studio's changes are lost")]
        return self.number("What should happen to them?", entries) == 1


def _instance_detail(row: Dict[str, Any]) -> str:
    parts = [placement.NAMES.get(placement.type_of(row.get("target") or ""), (row.get("target") or "?").title())]
    if row.get("status") == instances.DRAFT:
        parts.append("Draft")
    if row.get("url"):
        parts.append(str(row["url"]))
    return ", ".join(parts)
