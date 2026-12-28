# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Agent-scoped tool registration -- @kirak.agent("name").tool decorator.

kirak.agent("name") returns an AgentScope: registering a tool through it keeps the agent
unbuilt until its first use, so startup does not import pydantic-ai.
"""

from typing import Callable, Optional


class AgentScope:
    """Returned by kirak.agent(name). Provides the .tool decorator."""

    def __init__(self, agent_name: str, ai_module) -> None:
        self._agent_name = agent_name
        self._ai = ai_module

    def tool(self, fn: Optional[Callable] = None, **options):
        """Register fn as a tool on the named agent; options as KirakAgent.tool takes them
        (requires_confirmation, timeout, ends_run, retries).

        Usage: @kirak.agent("billing-agent").tool
               @kirak.agent("billing-agent").tool(requires_confirmation=True)
               kirak.agent("billing-agent").tool(ask_user, ends_run=True)
        """
        if fn is None:
            return lambda f: self.tool(f, **options)
        self._ai.add_tool(self._agent_name, fn, **options)
        return fn

    async def run(self, prompt: str, **kwargs) -> dict:
        """Run the agent with the given prompt."""
        return await self._ai.run_agent({"agent": self._agent_name, "prompt": prompt, **kwargs})

    async def resume(self, approval_id: str) -> dict:
        """Resume a paused agent run that was waiting for tool-call approval."""
        return await self._ai.resume_agent(approval_id, agent_name=self._agent_name)
