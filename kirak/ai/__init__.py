# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from .exceptions import (
    AIConfigurationError,
    AIException,
    AIServiceError,
    AITimeoutError,
    AIValidationError,
    ToolFailure,
)
from .agent_scope import AgentScope
from .agent_definition import AgentDefinition
from .deps import KirakDeps
from .agent_loop import build_trace, build_usage_dict

__all__ = [
    "AI",
    "AIException",
    "AIServiceError",
    "AIConfigurationError",
    "AIValidationError",
    "AITimeoutError",
    "ToolFailure",
    "AgentScope",
    "AgentDefinition",
    "KirakDeps",
    "KirakAgent",
    "build_trace",
    "build_usage_dict",
    "ConversationStore",
    "CONVERSATION_TTL_SECONDS",
]

from kirak.core.module_registry import register_agent_scope, register_module


# Imported on first use. KirakAgent imports pydantic_ai (about 23 MB): loaded when an agent is
# built, not on `import kirak`, so it stays out of a Worker's deploy snapshot. AI and
# the sessions import the web runtime (BaseModule, the request context): loaded when the
# module starts, not by `kirak validate` reading kirak.ai.model_prices.
_LAZY = {
    "AI": ".ai",
    "KirakAgent": ".kirak_agent",
    "ConversationStore": ".sessions",
    "CONVERSATION_TTL_SECONDS": ".sessions",
}


def __getattr__(name):
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(module, __name__), name)


def _factory(k):
    # Fail on first kirak.ai access, not mid-request; Kirak.__getattr__ turns this
    # ImportError into a "pip install 'kirak[ai]'" hint. Found, not imported: see __getattr__.
    import importlib.util
    if importlib.util.find_spec("pydantic_ai") is None:
        raise ModuleNotFoundError("No module named 'pydantic_ai'", name="pydantic_ai")
    from .ai import AI

    return AI(auth=k.auth, kirak_instance=k)


register_module("ai", _factory)
register_agent_scope(AgentScope)
