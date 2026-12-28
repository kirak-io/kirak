# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Checks of agent files (agents/*.json): every problem, not just the first.

check_agent(data) is what the agent loader runs at startup (the schema). check_agents()
adds, for `kirak validate`, what startup checks later or not at all: duplicate names, the
instructions file, and whether each model's provider is known and installed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from kirak import schemas
from kirak.core.problems import Problem, error, warning
from kirak.validation.models import schema_code

DUPLICATE_AGENT = "duplicate_agent"
INSTRUCTIONS_FILE_MISSING = "instructions_file_missing"
UNKNOWN_MODEL_PROVIDER = "unknown_model_provider"
MODEL_PROVIDER_NOT_INSTALLED = "model_provider_not_installed"
AGENTS_WITHOUT_AI_MODULE = "agents_without_ai_module"
UNKNOWN_MCP_TOOLSET = "unknown_mcp_toolset"
GUEST_AGENT_WITH_CONFIRMATION_TOOLS = "guest_agent_with_confirmation_tools"
OUTPUT_SCHEMA_UNRESOLVABLE = "output_schema_unresolvable"
BUDGET_NOT_ENFORCED = "budget_not_enforced"

_MODEL_KEYS = ("model", "fallback_model", "reviewer_model")


def _mcp_server_names(root: Path) -> set:
    mcp_dir = root / "mcp"
    if not mcp_dir.is_dir():
        return set()
    return {p.stem for p in mcp_dir.glob("*.json")}


def check_agent(data: Any, file: str) -> List[Problem]:
    """Every schema problem of one agent file, as startup reports them."""
    errors = sorted(schemas.iter_errors("agent", data), key=lambda e: list(map(str, e.absolute_path)))
    problems = []
    for e in errors:
        path = schemas.error_path(e)
        problems.append(error(schema_code(e.validator), schemas.describe_error(e), file,
                              "" if path == "root" else path))
    return problems


def _output_schema_problem(data: Dict[str, Any], file: str) -> Optional[Problem]:
    import importlib
    dotted = data.get("output_schema")
    if not dotted:
        return None
    module_path, class_name = dotted.rsplit(".", 1)
    try:
        module = importlib.import_module(module_path)
    except ImportError as e:
        return error(OUTPUT_SCHEMA_UNRESOLVABLE,
                     f"output_schema '{dotted}': cannot import module '{module_path}': {e}",
                     file, "output_schema")
    if not hasattr(module, class_name):
        return error(OUTPUT_SCHEMA_UNRESOLVABLE,
                     f"output_schema '{dotted}': module '{module_path}' has no class '{class_name}'",
                     file, "output_schema")
    return None


def _budget_problem(data: Dict[str, Any], file: str, ai_config: Mapping[str, Any]) -> Optional[Problem]:
    """max_budget_usd on a model with no price: pydantic-ai cannot cost its runs, so the budget
    never stops one (Gemma on Bedrock's OpenAI-compatible endpoint)."""
    model = data.get("model")
    if data.get("max_budget_usd") is None or not isinstance(model, str):
        return None
    try:
        from kirak.ai.model_prices import is_priced
        priced = is_priced(model, ai_config.get("model_prices") or {})
    except ImportError:
        return None  # no AI extra installed: _model_problems reports that
    if priced:
        return None
    return warning(BUDGET_NOT_ENFORCED, (
        f"max_budget_usd is set, but {model} has no price, so its runs have no cost and the budget "
        f"never stops one. Add its price to kirak.json ai.model_prices: "
        f"{{\"{model}\": {{\"input\": <USD per 1M tokens>, \"output\": <USD per 1M tokens>}}}}"
    ), file, "max_budget_usd")


def _model_problems(data: Dict[str, Any], file: str, extras: Optional[Set[str]]) -> List[Problem]:
    from kirak.catalog import assemble
    from kirak.catalog.specs.ai import MODEL_PROVIDERS

    by_prefix = {prefix: p for p in MODEL_PROVIDERS for prefix in p.prefixes}
    problems = []
    for key in _MODEL_KEYS:
        model = data.get(key)
        if not isinstance(model, str) or ":" not in model:
            continue
        prefix = model.split(":", 1)[0]
        provider = by_prefix.get(prefix)
        if provider is None:
            problems.append(warning(UNKNOWN_MODEL_PROVIDER, (
                f"'{key}' uses provider '{prefix}', which Kirak has no extra for; pydantic-ai may still "
                f"support it if its SDK is installed. Known: {', '.join(sorted(by_prefix))}"
            ), file, key))
        elif not assemble.is_installed(provider.pip_extra, provider.install_check, extras):
            problems.append(error(MODEL_PROVIDER_NOT_INSTALLED, (
                f"'{key}' uses {provider.name}, which is not installed: {assemble.install_hint(provider.pip_extra)}"
            ), file, key))
    return problems


def check_agents(agents: Dict[str, Any], root: Path, *, ai_enabled: bool,
                 available_extras: Optional[Iterable[str]] = None,
                 models: Optional[Mapping[str, Any]] = None,
                 modules: Optional[Iterable[str]] = None,
                 ai_config: Optional[Mapping[str, Any]] = None) -> List[Problem]:
    """Every problem in a project's agent files. `agents` maps file (relative to root) -> data.
    ai_config: kirak.json "ai" (its model_prices), for the budget check."""
    from kirak.catalog import assemble

    extras = assemble.covered_extras(available_extras) if available_extras is not None else None
    problems: List[Problem] = []
    names: Dict[str, str] = {}
    for file, data in agents.items():
        structure = check_agent(data, file)
        problems.extend(structure)
        if structure or not isinstance(data, dict):
            continue
        name = data["name"]
        if name in names:
            problems.append(error(DUPLICATE_AGENT, f"Agent name '{name}' is also used by {names[name]}.", file, "name"))
        names.setdefault(name, file)
        instructions_file = data.get("instructions_file")
        if instructions_file and not (root / Path(file).parent / instructions_file).is_file():
            problems.append(error(INSTRUCTIONS_FILE_MISSING, (
                f"instructions_file '{instructions_file}' does not exist next to {file}."
            ), file, "instructions_file"))
        problems.extend(_model_problems(data, file, extras))
        budget = _budget_problem(data, file, ai_config or {})
        if budget:
            problems.append(budget)
        schema_problem = _output_schema_problem(data, file)
        if schema_problem:
            problems.append(schema_problem)
        if data.get("access") == "Guest":
            from kirak.core.tool_declarations import needs_confirmation, parse_tools as _pt
            tool_data = data.get("tools") or {}
            if isinstance(tool_data, dict):
                confirmation_names = [t.name for t in _pt(tool_data) if needs_confirmation(t, models or {})]
                if confirmation_names:
                    problems.append(error(
                        GUEST_AGENT_WITH_CONFIRMATION_TOOLS,
                        f"access 'Guest' is incompatible with requires_confirmation "
                        f"(tools: {', '.join(confirmation_names)}). "
                        "Approvals require an authenticated caller; set access to 'User' or higher.",
                        file, "access",
                    ))

        if models is not None:
            from kirak.core.tool_declarations import parse_tools, tool_problems
            tool_data = data.get("tools") or {}
            if isinstance(tool_data, dict):
                decls = parse_tools(tool_data)
                problems.extend(tool_problems(decls, models, modules or [], file=file, path="tools",
                                             context="agent"))
        toolset_data = data.get("toolsets") or {}
        if isinstance(toolset_data, dict) and toolset_data:
            known_servers = _mcp_server_names(root)
            for ts_name, ts_opts in toolset_data.items():
                url = (ts_opts or {}).get("url")
                if url is None and ts_name not in known_servers:
                    problems.append(error(
                        UNKNOWN_MCP_TOOLSET,
                        f"toolset '{ts_name}' has no 'url' and no matching mcp/{ts_name}.json",
                        file, f"toolsets.{ts_name}",
                    ))
    if agents and not ai_enabled:
        problems.append(warning(AGENTS_WITHOUT_AI_MODULE, (
            "The project has agent files but the ai module is not enabled in kirak.json \"modules\"; "
            "they are not loaded."
        ), next(iter(agents)), ""))
    return problems
