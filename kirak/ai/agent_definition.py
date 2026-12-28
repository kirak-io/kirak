# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AgentDefinition -- data model for declarative agent files.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Union

from kirak.core.tool_declarations import ToolDeclaration


@dataclass
class ToolsetDeclaration:
    name: str
    url: Optional[str] = None   # None = Kirak-own server; str = external server URL


@dataclass
class AgentDefinition:
    name: str
    description: str
    model: str
    instructions: str
    tools: List[ToolDeclaration]
    input_schema: dict
    output_schema: Optional[type]
    conversation: bool = True
    max_turns: int = 10
    max_budget_usd: Optional[float] = None
    require_tool_use: bool = False
    access: str = "User"            # "Guest" | "User" | "Admin" | "System"
    rate_limit_per_minute: int = 60
    goal_condition: Optional[str] = None
    max_iterations: int = 1
    reviewer_model: Optional[str] = None
    fallback_model: Optional[str] = None
    quality_rubric: Optional[str] = None
    quality_threshold: int = 2
    temperature: Optional[float] = None
    thinking: Union[bool, str, None] = None   # pydantic-ai's unified thinking setting
    source_file: str = ""
    toolsets: List[ToolsetDeclaration] = field(default_factory=list)


def check_tool_options(defn: AgentDefinition, fn, requires_confirmation: bool = False,
                       ends_run: bool = False) -> None:
    """Refuse tool options the agent cannot honour, when the tool is registered (not when the
    agent is first built, which may be long after startup)."""
    from .exceptions import AIConfigurationError

    name = getattr(fn, "__name__", None)
    if ends_run and (requires_confirmation or not name):
        raise AIConfigurationError(
            f"Agent '{defn.name}': a tool that ends the run needs a name and cannot "
            f"require confirmation (tool: {name or repr(fn)})."
        )
    if requires_confirmation and defn.access == "Guest":
        raise AIConfigurationError(
            f"Agent '{defn.name}': access 'Guest' is incompatible with requires_confirmation "
            f"(tool: {name or repr(fn)}). Approvals require an authenticated caller; "
            "set access to 'User' or higher."
        )
