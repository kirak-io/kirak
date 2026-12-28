# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The deploy's step list on stderr: the CLI's own steps, then Studio's job steps under
the CLI's words.

In a terminal, a live list: the running row turns an ASCII spinner, a finished row is `ok` with its time, measured
here for the CLI's steps and from Studio's step times. "Starting your app" names what the hand-off is
doing (Studio's sub-step). A question ends the list, and the next step starts a new one. Off a terminal, or on the
no-input path, one plain line per row as it starts, and one per new sub-step.

    ok     Checking your project  1s
    ok     Contacting Kirak Studio  0s
    ok     Uploading your project  4s
    ok     Checking your configuration  5s
    /      Starting your app (building the image)
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import typer

from kirak.cli import output
from kirak.cli.deploy.constants import (
    STEP_DONE, STEP_EXTRACTING, STEP_PROJECT, STEP_REUSED, STEP_SECRETS, STEP_STOPPED, STEP_STUDIO, STEP_UPLOAD,
)

_CLI_ROWS = {
    STEP_PROJECT: "Checking your project",
    STEP_STUDIO: "Contacting Kirak Studio",
    STEP_SECRETS: "Saving your secrets",
    STEP_UPLOAD: "Uploading your project",
}
# A step -> the row it is shown under. Studio's `keys` has no row: the CLI pushes the secrets itself.
ROWS = {
    **_CLI_ROWS,
    STEP_EXTRACTING: "Uploading your project",
    "checking": "Checking your configuration",
    "validating": "Checking your configuration",
    "migration": "Checking database changes",
    "saving": "Saving the new version",
    "deploying": "Starting your app",
}
# Studio's hosting step while the job is `deploying`
SUB_STEPS = {
    "provisioning": "setting up the database or server",
    "address": "setting up the address",
    "building": "building the image",
    "installing": "installing packages",
    "migrating": "updating the database",
    "uploading": "uploading the app",
    "starting": "starting the app",
    "testing": "checking that it answers",
    "switching": "switching traffic to it",
    "finishing": "finishing",
}
REUSED_TEXT = "These files are already deploying; following that deploy."
# Studio re-runs a job that failed on its side (its status says `retrying`)
RETRYING = "retrying"
RETRYING_LINE = "  Studio is retrying the job..."
SPINNER = "|/-\\"
_STUDIO_TIME = "%Y-%m-%dT%H:%M:%SZ"
_FRAMES_PER_SECOND = 8


def _duration(elapsed: float) -> str:
    seconds = int(round(elapsed))
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


def _seconds_between(start: Optional[str], end: Optional[str]) -> Optional[int]:
    """Whole seconds between two of Studio's timestamps (%Y-%m-%dT%H:%M:%SZ); None when either is missing."""
    if not start or not end:
        return None
    try:
        began = datetime.strptime(start, _STUDIO_TIME)
        ended = datetime.strptime(end, _STUDIO_TIME)
    except ValueError:
        return None
    return max(0, int((ended - began).total_seconds()))


def _stdout_terminal() -> bool:
    return sys.stdout.isatty()


def terminal_claim_code(root: Path, interactive: bool) -> Optional[str]:
    """The preview's claim code, only for a person at a terminal: anyone with the code and the link can
    claim the app, and CI logs are often shared."""
    from kirak.cli.deploy.state import load_deploy_state

    if not interactive or not _stdout_terminal():
        return None
    return (load_deploy_state(root) or {}).get("claim_code")


# The state of the last row: finished rows above it are always ok
_RUNNING = "running"
_DONE = "done"
_STOPPED = "stopped"


class StepList:
    """The progress callback of execute_deploy: (step, fraction) -> the step list on stderr."""

    def __init__(self, live: bool, console: Any = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._live_wanted = live
        self._console = console
        self._clock = clock
        self._live: Any = None
        self._lock = threading.Lock()  # the live display redraws from its own thread
        self._reset()

    def _reset(self) -> None:
        """An empty list: the first one, or the one after a question."""
        self._started: Optional[float] = None
        self._texts: List[str] = []
        self._state = _RUNNING
        self._seconds: Dict[str, int] = {}  # a row's time, from Studio's step times
        self._own_seconds: Dict[str, float] = {}  # a row's time, measured here
        self._measuring: Optional[Tuple[str, float]] = None  # the CLI's step running now: (its row, its start)
        self._sub: Optional[str] = None
        self._retrying = False

    def __call__(self, step: str, _fraction: float) -> None:
        if step == STEP_REUSED:
            self._print(REUSED_TEXT)
            return
        if step in (STEP_DONE, STEP_STOPPED):
            self._end(_DONE if step == STEP_DONE else _STOPPED, total=step == STEP_DONE)
            return
        text = ROWS.get(step)
        if text is None:
            return
        with self._lock:
            if self._state != _RUNNING:
                self._reset()
            if text in self._texts:
                # Studio's `extracting` is under the CLI's upload row, which a first deploy's secrets row follows
                if step not in _CLI_ROWS:
                    self._stop_measuring()
                return
            self._stop_measuring()
            if not self._texts:
                self._started = self._clock()
            if step in _CLI_ROWS:
                self._measuring = (text, self._clock())
            self._texts.append(text)
        if not self._live_wanted:
            typer.echo(f"{text}...", err=True)
            return
        self._start_live()

    def pause(self) -> None:
        """Before a question: the running row is done, and nothing is drawn over the question."""
        if self._texts and self._state == _RUNNING:
            self._end(_DONE)

    def close(self, ok: bool) -> None:
        """End a list still running once the deploy returned; a list already ended stays as it is."""
        if self._texts and self._state == _RUNNING:
            self._end(_DONE if ok else _STOPPED)

    def uploaded(self) -> None:
        """Studio has the upload: its `extracting` counts from here, before the first poll reports it."""
        with self._lock:
            self._stop_measuring()

    def _stop_measuring(self) -> None:
        """Keep the time of the CLI's step running now. The caller holds the lock."""
        if self._measuring is None:
            return
        text, began = self._measuring
        self._own_seconds[text] = self._clock() - began
        self._measuring = None

    def status(self, answer: Dict[str, Any]) -> None:
        """Studio's job status at a poll: its step times, while deploying the hand-off's sub-step, and
        whether Studio is retrying the job."""
        seconds: Dict[str, int] = {}
        for step in answer.get("steps") or []:
            text = ROWS.get(step.get("name"))
            took = _seconds_between(step.get("started_at"), step.get("finished_at"))
            if text is not None and took is not None:
                seconds[text] = seconds.get(text, 0) + took
        sub = SUB_STEPS.get(answer.get("sub_step") or "") if answer.get("step") == "deploying" else None
        retrying = bool(answer.get("retrying"))
        with self._lock:
            self._seconds = seconds
            changed = sub != self._sub
            self._sub = sub
            started_retrying = retrying and not self._retrying
            self._retrying = retrying
        if changed and sub and not self._live_wanted:
            typer.echo(f"  {sub}...", err=True)
        if started_retrying and not self._live_wanted:
            typer.echo(RETRYING_LINE, err=True)

    def total(self) -> str:
        return _duration(self._clock() - (self._started or 0.0))

    def rows(self) -> List[output.Row]:
        """The list as Gutter rows: finished rows ok, the running one a spinner frame, a stopped one unmarked."""
        with self._lock:
            if not self._texts:
                return []
            rows: List[output.Row] = [(output.OK_LABEL, self._timed(text), "") for text in self._texts[:-1]]
            if self._state == _RUNNING:
                last = SPINNER[int(time.monotonic() * _FRAMES_PER_SECOND) % len(SPINNER)]
                note = RETRYING if self._retrying else self._sub
                text = self._texts[-1] + (f" ({note})" if note else "")
            else:
                last = output.OK_LABEL if self._state == _DONE else ""
                text = self._timed(self._texts[-1]) if self._state == _DONE else self._texts[-1]
            rows.append((last, text, ""))
        return rows

    def _timed(self, text: str) -> str:
        if text not in self._seconds and text not in self._own_seconds:
            return text
        return f"{text}  {_duration(self._own_seconds.get(text, 0.0) + self._seconds.get(text, 0))}"

    def __rich_console__(self, console: Any, options: Any) -> Any:
        yield output.Gutter(self.rows())

    def _print(self, text: str) -> None:
        if self._live is None:
            typer.echo(text, err=True)
            return
        self._live.console.print(text, markup=False, highlight=False, crop=False)

    def _start_live(self) -> None:
        if self._live is not None:
            return
        from rich.console import Console
        from rich.live import Live

        console = self._console or Console(file=sys.stderr, highlight=False, emoji=False, markup=False)
        self._live = Live(self, console=console, refresh_per_second=_FRAMES_PER_SECOND, transient=False)
        self._live.start()

    def _end(self, state: str, total: bool = False) -> None:
        """Stop the live display on its final rows, then print the total time. What stopped a list is printed by
        the caller."""
        with self._lock:
            self._stop_measuring()
            self._state = state
        if self._live is not None:
            self._live.stop()  # draws the final rows
        if total:
            self._print(f"Done in {self.total()}.")
        self._live = None
