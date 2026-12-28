# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""`data.needs`: the one shape of a deploy stop where the user must choose.

    {"code": "INSTANCE_REQUIRED",              the problem's code
     "question": "Which instance ... go to?",  for the user
     "choices": [{"label": "...",              for the user
                  "flags": ["--instance", "staging"],   add to `kirak deploy` to take it
                  "params": {"instance": "staging"},    the same for the Dev MCP kirak_deploy tool
                  "available": true, "reason": null,              why it cannot be taken, when it cannot
                  "price": null,                                  monthly price when it is bought, else null
                  "run_first": null}]}                            a command to run before deploying again

An agent shows the question and the choices to the user, runs `run_first` if the chosen one has it, then runs the
deploy again with its flags (or params).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def choice(label: str, params: Optional[Dict[str, Any]] = None, available: bool = True,
           reason: Optional[str] = None, price: Optional[str] = None, run_first: Optional[str] = None) -> Dict[str, Any]:
    params = params or {}
    return {"label": label, "flags": _flags(params), "params": params, "available": available, "reason": reason,
            "price": price, "run_first": run_first}


def needs(code: str, question: str, choices: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"code": code, "question": question, "choices": choices}


def _flags(params: Dict[str, Any]) -> List[str]:
    """The CLI flags of the MCP params: allow_data_loss=True is --allow-data-loss, instance="qa" is --instance qa."""
    flags: List[str] = []
    for name, value in params.items():
        flag = "--" + name.replace("_", "-")
        flags.extend([flag] if value is True else [flag, str(value)])
    return flags
