# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Official SDKs and coding-agent integrations that GET /docs links to.

An entry without a url is not shown anywhere: set the url once it is published.
"""
from kirak.catalog.types import ResourceSpec

SDKS = (
    ResourceSpec("React"),
    ResourceSpec("Flutter"),
    ResourceSpec("Node.js"),
)

AGENT_INTEGRATIONS = (
    ResourceSpec("Claude Code"),
    ResourceSpec("Codex"),
    ResourceSpec("GitHub Copilot"),
    ResourceSpec("Antigravity"),
)
