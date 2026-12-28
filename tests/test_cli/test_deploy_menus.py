# SPDX-License-Identifier: Apache-2.0
"""The terminal's questions in a deploy: numbered prompts in the shared
labels, Enter cancels, nothing bought."""
import pytest
from rich.console import Console

from kirak.cli.deploy import menus

class Terminal:
    """A Prompter with the answers typed scripted, and what it printed as plain text (colour off, no wrap)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []
        self.lines = []
        self.prompter = menus.Prompter(self.ask, self.show)

    def ask(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)

    def show(self, renderable):
        console = Console(width=10_000, color_system=None, highlight=False)
        with console.capture() as captured:
            console.print(renderable)
        self.lines.extend(line.rstrip() for line in captured.get().splitlines())


class TestNumber:
    def test_a_menu_is_a_hint_line_numbered_rows_and_an_ok_line_for_the_answer(self):
        terminal = Terminal("2")

        assert terminal.prompter.number("Which?", [("one", "first"), ("two", "second")]) == 1
        assert terminal.lines == ["hint   Which?", "       1) one  first", "       2) two  second", "ok     two"]
        assert terminal.prompts == ["Choose 1-2 (Enter to cancel)"]

    def test_a_wrong_answer_is_asked_again(self):
        terminal = Terminal("0", "abc", "1")

        assert terminal.prompter.number("Which?", [("one", "")]) == 0
        assert terminal.lines.count("warn   Enter a number from 1 to 1.") == 2

    def test_enter_cancels(self):
        with pytest.raises(menus.Cancelled):
            Terminal("").prompter.number("Which?", [("one", "")])


ROWS = [{"id": "i1", "name": "production", "target": "essential", "status": "running",
         "url": "https://app.kirak.dev"},
        {"id": "i2", "name": "staging", "target": "byoc", "status": "draft", "url": None}]


class TestChooseInstance:
    def test_the_instances_with_drafts_marked_then_new_instance(self):
        terminal = Terminal("2")

        assert terminal.prompter.choose_instance(ROWS) == "i2"
        assert terminal.lines[:4] == [
            "hint   Which instance should this deploy go to?",
            "       1) production    Essential, https://app.kirak.dev",
            "       2) staging       Own cloud, Draft",
            "       3) New instance  deploy this app to one more instance",
        ]

    def test_new_instance_then_its_name(self):
        terminal = Terminal("3", " qa ")

        assert terminal.prompter.choose_instance(ROWS) == menus.NEW_INSTANCE
        assert terminal.prompter.name_instance() == "qa"

    def test_an_empty_name_cancels(self):
        with pytest.raises(menus.Cancelled):
            Terminal("").prompter.name_instance()


class TestQuestionsAfterTheUpload:
    def test_keep_the_data_is_first(self):
        terminal = Terminal("1")

        assert terminal.prompter.confirm_data_loss(["table drafts"]) is False
        assert terminal.lines[:4] == ["warn   This update permanently deletes data from your live database:",
                                      "       table drafts", "hint   Deploy anyway?",
                                      "       1) Keep the data (recommended)  your live app and its data are unchanged"]

    def test_the_second_entry_deletes_it(self):
        assert Terminal("2").prompter.confirm_data_loss(["table drafts"]) is True

    def test_get_them_or_replace_them(self):
        terminal = Terminal("1")

        assert terminal.prompter.replace_studio_changes("git pull origin main", None) is False
        assert "       1) Get them                     git pull origin main, then deploy again" in terminal.lines
        assert Terminal("2").prompter.replace_studio_changes("git pull", "https://github.com/x/pull/1") is True

    def test_an_older_pull_request_is_named(self):
        terminal = Terminal("1")

        terminal.prompter.replace_studio_changes("git pull", "https://github.com/x/pull/1")
        assert any("Review the changes (https://github.com/x/pull/1), then git pull" in line for line in terminal.lines)
