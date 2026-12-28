# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
How the app's process runs, for hosts that are not a long-running server process. A host's
entry sets these before the app starts; the defaults fit a server process.
"""

CONFIG_ONLY_IMPORT = "is Python code, which an instance run from config only does not load"

_request_bound = False
_config_only = False
_build_at_import = False


def set_request_bound() -> None:
    """The process runs only while it handles a request, so loops meant to run for the life
    of a process (the closed-account purge) do not start."""
    global _request_bound
    _request_bound = True


def request_bound() -> bool:
    return _request_bound


def set_config_only() -> None:
    """The app runs from config alone: Kirak imports no Python that config names (an agent's
    output_schema class, notification templates outside Kirak's package)."""
    global _config_only
    _config_only = True


def config_only() -> bool:
    return _config_only


def set_build_at_import() -> None:
    """The host saves the process's memory after the app is imported and starts from it (a
    Worker's deploy snapshot): create_kirak_app() builds Kirak when it is called, so the build
    is in the saved memory, and the lifespan only connects and starts. The build does no I/O and
    uses no randomness, so on_kirak_ready must be synchronous. It also imports no provider SDK,
    which the saved memory has no room for: provider config is checked but each instance is
    built on its first use, and AI agents are read from agents/ but built on their first run."""
    global _build_at_import
    _build_at_import = True


def build_at_import() -> bool:
    return _build_at_import
