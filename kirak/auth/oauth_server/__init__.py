# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Kirak as the OAuth 2.1 authorization server of its own MCP servers (kirak.json mcp.oauth), as
the MCP authorization spec describes it (2026-07-28).

    client   POST /mcp/<name>/ without a token -> 401, naming the metadata
             GET  /.well-known/oauth-protected-resource/mcp/<name>/
             GET  /.well-known/oauth-authorization-server
             POST /oauth/register, or a client metadata document's URL as its client_id
    browser  GET  /oauth/authorize -> the sign-in page (Kirak's /oauth/sign-in, or the app's)
    page     GET  /oauth/authorize/request    what to show the user
             POST /oauth/authorize/decision   the signed-in user's answer -> where to go next
    client   POST /oauth/token                code -> tokens, refresh token -> tokens
             POST /oauth/revoke

Public clients with PKCE (S256) only. A token opens the one MCP server it was asked for, as
the user who approved it, and nothing else of the app.

    protocol.py   errors, the MCP servers as resources, redirect URI rules
    clients.py    who is asking: registered clients and client metadata documents
    sealed.py     the sign-in request and the code: encrypted, nothing stored
    tokens.py     issue, refresh, revoke, and read tokens
    server.py     the flow
    routes.py     its HTTP endpoints
"""
