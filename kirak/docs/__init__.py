# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A running Kirak app describing its own HTTP API.

    surface.py    what the API is: public models, CRUD, GraphQL, module and custom endpoints
    markdown.py   GET /docs, written for AI agents
    views.py      its ?role= and ?models= views, cached, with ETags
    openapi.py    the per-model openapi.json
    offline.py    a project's module endpoints from its files, without starting it (Studio)

Both renderers read one ApiSurface, so they cannot disagree. It describes the routes and
models of a built app: a started one, or for offline.py one built without I/O.
"""
