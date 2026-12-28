# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AgentLoader -- scan agents/ directory, parse and resolve agent JSON files.

The shape of an agent file is kirak/schemas/agent.schema.json; this module
validates against it, then resolves what the schema cannot check (the
instructions file, the output_schema class).
"""

import importlib
import json
import os
import re
from pathlib import Path
from typing import Any, Optional, Tuple

from kirak import schemas
from kirak.catalog.specs import ai as _ai_specs

from kirak.core.tool_declarations import parse_tools
from kirak.core.runtime import CONFIG_ONLY_IMPORT, config_only

from .agent_definition import AgentDefinition, ToolsetDeclaration
from .exceptions import AIConfigurationError

_AGENTS_DIR = "agents"


def load_agents(agents_dir: str = _AGENTS_DIR) -> list:
    """Load all agent JSON files from the agents/ directory."""
    path = Path(agents_dir)
    if not path.exists():
        return []

    return [_load_one(f) for f in sorted(path.glob("*.json"))]


def _load_one(path: Path) -> AgentDefinition:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise AIConfigurationError(f"Invalid JSON in agent file {path}: {e}")

    raw = schemas.strip_schema_key(raw)
    if raw.get("output_schema") and config_only():
        # Checked before validation, which imports the class too
        raise AIConfigurationError(f"Agent file {path}: output_schema '{raw['output_schema']}' {CONFIG_ONLY_IMPORT}")
    _validate(raw, path)
    instructions = _resolve_instructions(raw, path)
    output_schema = _resolve_class(raw.get("output_schema"), path)
    tools = parse_tools(raw.get("tools") or {})

    if raw.get("access", "User") == "Guest":
        confirmation_tools = [t.name for t in tools if t.requires_confirmation is True]
        if confirmation_tools:
            raise AIConfigurationError(
                f"Agent '{raw['name']}': access 'Guest' is incompatible with requires_confirmation "
                f"(tools: {', '.join(confirmation_tools)}). "
                "Approvals require an authenticated caller; set access to 'User' or higher."
            )

    toolsets = _parse_toolsets(raw, path)

    return AgentDefinition(
        name=raw["name"],
        description=raw.get("description", ""),
        model=raw["model"],
        instructions=instructions,
        tools=tools,
        input_schema=raw.get("input_schema", {}),
        output_schema=output_schema,
        conversation=raw.get("conversation", True),
        max_turns=raw.get("max_turns", 10),
        max_budget_usd=raw.get("max_budget_usd"),
        require_tool_use=raw.get("require_tool_use", False),
        access=raw.get("access", "User"),
        rate_limit_per_minute=raw.get("rate_limit_per_minute", 60),
        goal_condition=raw.get("goal_condition"),
        max_iterations=raw.get("max_iterations", 1),
        reviewer_model=raw.get("reviewer_model"),
        fallback_model=raw.get("fallback_model"),
        quality_rubric=raw.get("quality_rubric"),
        quality_threshold=raw.get("quality_threshold", 2),
        temperature=raw.get("temperature"),
        thinking=raw.get("thinking"),
        source_file=str(path),
        toolsets=toolsets,
    )


def _validate(raw, path: Path) -> None:
    from kirak.validation.agents import check_agent

    problems = check_agent(raw, str(path))
    if problems:
        raise AIConfigurationError("\n".join(f"Agent file {path}: {p.message}" for p in problems))


def _resolve_instructions(raw: dict, path: Path) -> str:
    if "instructions_file" in raw:
        inst_path = path.parent / raw["instructions_file"]
        if not inst_path.exists():
            raise AIConfigurationError(
                f"instructions_file not found: {inst_path} (referenced by {path})"
            )
        text = inst_path.read_text(encoding="utf-8-sig")
        # Strip YAML frontmatter (--- ... ---) if present
        text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.DOTALL)
        return text.strip()
    return raw.get("instructions", "")


def _parse_toolsets(raw: dict, path: Path) -> list:
    entries = raw.get("toolsets") or {}
    if not isinstance(entries, dict) or not entries:
        return []

    _validate_toolsets_env(entries, path)

    result = []
    for name, opts in entries.items():
        url = (opts or {}).get("url") or None
        if url is None:
            _validate_own_server(name, path)
        result.append(ToolsetDeclaration(name=name, url=url))
    return result


# Provider prefix of a model -> the environment variables that can hold its key (pydantic-ai reads these), from
# the catalog, so startup checks what `kirak env` lists. A prefix not listed, or a model without one, is not checked.
PROVIDER_KEY_VARS = {prefix: provider.api_key_env for provider in _ai_specs.MODEL_PROVIDERS
                     for prefix in provider.prefixes if provider.api_key_env}


def _missing_key(model: Any) -> Optional[Tuple[str, ...]]:
    """The variables model's key could be in, when none is set; None when it is set or not checked."""
    if not model:
        return None
    provider, sep, _ = str(model).partition(":")
    names = PROVIDER_KEY_VARS.get(provider) if sep else None
    if not names or any(os.environ.get(name) for name in names):
        return None
    return names


def validate_model_keys(definitions, default_model: Optional[str] = None) -> None:
    """Fail startup when the provider key of a model an agent uses (model, fallback_model, reviewer_model), or of
    ai.default_model, is not set, naming the agent. The same models `kirak env` lists the keys of. Builds nothing."""
    for defn in definitions:
        for model in (defn.model, getattr(defn, "fallback_model", None), getattr(defn, "reviewer_model", None)):
            names = _missing_key(model)
            if names:
                raise AIConfigurationError(
                    f"Agent '{defn.name}' uses model '{model}', which needs one of "
                    f"{' or '.join(names)} set in the environment."
                )
    names = _missing_key(default_model)
    if names:
        raise AIConfigurationError(
            f"ai.default_model is '{default_model}', which needs one of {' or '.join(names)} set in the environment."
        )


def _validate_toolsets_env(entries: dict, path: Path) -> None:
    try:
        from pydantic_ai.mcp import MCPToolset as _  # noqa: F401
    except ImportError:
        agent_name = path.stem
        raise AIConfigurationError(
            f"Agent '{agent_name}' declares toolsets but the FastMCP client is not installed. "
            "Install it with: pip install 'kirak[ai-mcp]'"
        )


def _validate_own_server(name: str, agent_path: Path) -> None:
    # The project root is the parent of the agents/ folder the file was loaded from
    mcp_file = agent_path.parent.parent / "mcp" / f"{name}.json"
    if not mcp_file.exists():
        raise AIConfigurationError(
            f"Agent '{agent_path.stem}' declares toolset '{name}' with no 'url', "
            f"but mcp/{name}.json does not exist. "
            "Create the server file or add a 'url' for an external server."
        )


def _resolve_class(dotted_path, path: Path):
    if dotted_path is None:
        return None
    try:
        module_path, class_name = dotted_path.rsplit(".", 1)
        module = importlib.import_module(module_path)
        return getattr(module, class_name)
    except (ImportError, AttributeError, ValueError) as e:
        raise AIConfigurationError(
            f"Cannot resolve output_schema '{dotted_path}' in {path}: {e}"
        )


