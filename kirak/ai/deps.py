# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""KirakDeps -- universal per-request context for all AI agent runs."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class KirakDeps:
    current_user: dict       # resolved from request auth
    kirak: Any               # kirak instance for module access in tools
    extra_context: str = ""  # dynamic system prompt fragment, injected per request
    context: dict = field(default_factory=dict)  # app-specific per-request state
    bearer_token: str = ""   # raw bearer token forwarded to Kirak-own MCP toolsets
    client_ip: str = ""      # the HTTP caller's IP; model rate_limit keys native tools by it
