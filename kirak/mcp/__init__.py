# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""MCP module: MCP servers declared in mcp/*.json (see module.py).

kirak.mcp.definitions reads and checks server files without the MCP SDK. The module itself
needs the SDK v2 (pip install "kirak[mcp]"); without it the module is not registered, and
"mcp" in kirak.json modules fails with an install hint.
"""
from kirak.core.module_check import module_exists
from kirak.core.module_registry import register_module

# Present in the MCP SDK v2 only.
_SDK_MODULE = "mcp.server.mcpserver"


def _factory(kirak):
    from .module import MCP

    return MCP(kirak_instance=kirak)


try:
    _sdk_installed = module_exists(_SDK_MODULE)
except ImportError:
    _sdk_installed = False

if _sdk_installed:
    register_module("mcp", _factory)
