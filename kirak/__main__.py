# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""python -m kirak: the kirak CLI, for when the kirak script is not on PATH (e.g. a
coding tool starting `python -m kirak dev mcp` with the project's venv Python)."""

from kirak.cli import _app

_app(prog_name="kirak")
