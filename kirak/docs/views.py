# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
GET /docs and its narrower views: ?role=<role> and ?models=a,b.

The full document is rendered once at startup; a view is rendered on first request and kept
in a bounded cache. Each body comes with an ETag, so a caller that already has it gets 304.
"""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from typing import Any, Optional, Tuple

from kirak.docs.markdown import render_markdown
from kirak.docs.surface import ApiSurface, for_models, for_role

# Role and model names are echoed into a document agents read: nothing else gets in.
_NAME = re.compile(r"^[A-Za-z0-9_.*-]{1,64}$")
_CACHED_VIEWS = 64


def _etag(body: str) -> str:
    return '"' + hashlib.sha256(body.encode("utf-8")).hexdigest()[:16] + '"'


class DocsViews:
    def __init__(self, surface: ApiSurface, kirak: Any) -> None:
        self._surface = surface
        self._kirak = kirak
        self.full = self._render(None, ())
        self._view = lru_cache(maxsize=_CACHED_VIEWS)(self._render)

    def get(self, role: Optional[str], models: Optional[str]) -> Tuple[str, str]:
        """(markdown, etag) for the query parameters. Raises ValueError for a malformed name
        or a model that is not available."""
        names = tuple(sorted({n.strip() for n in (models or "").split(",") if n.strip()}))
        role = role.strip() if role and role.strip() else None
        for name in (role,) + names if role else names:
            if not _NAME.match(name):
                raise ValueError("role and models take names made of letters, digits, _ . * -")
        if role is None and not names:
            return self.full
        return self._view(role, names)

    def _render(self, role: Optional[str], models: Tuple[str, ...]) -> Tuple[str, str]:
        surface = self._surface
        if models:
            surface = for_models(surface, list(models))
        if role is not None:
            surface = for_role(surface, role)
        body = render_markdown(surface, self._kirak)
        return body, _etag(body)
