# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Whether a module is installed, for install checks.

importlib.util.find_spec("a.b.c") imports the packages a and a.b to find c. For the MCP SDK
that loads most of the SDK (2 s) on every `kirak catalog` and every `import kirak`, just to
learn that it is there. module_exists walks the parents' search paths instead, so no package
__init__ runs. It finds modules that exist as files or directories; a submodule a package
only creates when its __init__ runs is not found (no install check names one).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util


def module_exists(dotted: str) -> bool:
    """Whether `dotted` can be imported, without importing it or its parent packages."""
    top, *rest = dotted.split(".")
    spec = importlib.util.find_spec(top)
    for part in rest:
        if spec is None or spec.submodule_search_locations is None:
            return False
        spec = importlib.machinery.PathFinder.find_spec(part, list(spec.submodule_search_locations))
    return spec is not None
