# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Keeps the file named by "sdk.types" in kirak.json up to date while `kirak run` serves the project.

uvicorn restarts the app for a change to a Python file only, so a model's change is looked for here,
in a thread of the process that started uvicorn. That process survives the restarts.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

from kirak.cli import output
from kirak.cli.commands.gen import DEFAULT_LANGUAGE, configured_types, types_facts
from kirak.cli.project import developer_redactor
from kirak.core.manifest import DEFAULT_MANIFEST_FILENAME, LOCAL_OVERRIDE_FILENAME

POLL_SECONDS = 1.0
_JSON_FOLDERS = ("models", "agents", "mcp")

Signature = Dict[Path, Tuple[int, int]]


def _signature(root: Path) -> Signature:
    """Modification time and size of every file the types are read from."""
    from kirak.validation.code import _python_files

    paths = [root / DEFAULT_MANIFEST_FILENAME, root / LOCAL_OVERRIDE_FILENAME, *_python_files(root)]
    for folder in _JSON_FOLDERS:
        paths.extend((root / folder).glob("*.json"))
    signature = {}
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue  # optional, or deleted since it was listed
        signature[path] = (stat.st_mtime_ns, stat.st_size)
    return signature


def _refresh(root: Path) -> Tuple[Optional[str], Optional[str]]:
    """Write the types file when it is stale: (the file written, the reason it could not be)."""
    try:
        types = configured_types(root)
        if types is None:
            return None, None
        folder = types.path.parent
        if not folder.is_dir():
            # A server without the frontend beside it must not get a folder for it
            return None, f"the folder {folder} does not exist. Create it, or run `kirak gen types` once."
        data, _ = types_facts(DEFAULT_LANGUAGE, None, False, None, str(root))
    except Exception as exc:  # the server keeps running, with the last good file in place
        return None, str(exc) or type(exc).__name__
    return (data["file"] if data["written"] else None), None


def _watch(root: Path, stop: threading.Event) -> None:
    done: Optional[Signature] = None
    previous: Optional[Signature] = None
    reported: Optional[str] = None
    while not stop.is_set():
        try:
            current = _signature(root)
        except OSError:
            current = previous  # a folder changed while it was read
        # An editor may still be saving: act once two looks in a row agree
        if current is not None and current != done and (done is None or current == previous):
            done = current
            written, problem = _refresh(root)
            if written:
                output.echo(output.ok(f"Wrote {written}"), developer_redactor(root), err=True)
            if problem and problem != reported:
                output.echo(output.warn(f"The types were not refreshed: {problem}"), developer_redactor(root), err=True)
            reported = problem
        previous = current
        stop.wait(POLL_SECONDS)


def start(root: Path) -> Optional[threading.Event]:
    """Refresh the types now and after each change, in the background. Set the returned event to stop.
    None when kirak.json names no file."""
    if configured_types(root) is None:
        return None
    stop = threading.Event()
    threading.Thread(target=_watch, args=(root, stop), name="kirak-types-refresh", daemon=True).start()
    return stop
