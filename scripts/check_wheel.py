# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Check that a built wheel ships exactly the Python modules in kirak/.

    python scripts/check_wheel.py dist/kirak-*.whl   exit 1 when they differ

A wheel built in the working tree (`python -m build --wheel`) copies kirak/ into
build/lib and packs build/lib, which keeps modules deleted from kirak/ since the last
build: the wheel then ships code that no longer exists, and can fail on import.
`python -m build` builds the wheel from the sdist, which has no build/lib.
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from typing import List, Set

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "kirak"


def source_modules(root: Path = REPO_ROOT) -> Set[str]:
    return {path.relative_to(root).as_posix() for path in (root / PACKAGE).rglob("*.py")}


def wheel_modules(wheel: Path) -> Set[str]:
    with zipfile.ZipFile(wheel) as archive:
        return {name for name in archive.namelist() if name.startswith(f"{PACKAGE}/") and name.endswith(".py")}


def problems(wheel: Path, root: Path = REPO_ROOT) -> List[str]:
    shipped, source = wheel_modules(wheel), source_modules(root)
    found = [f"{name}: in the wheel, not in {PACKAGE}/ (stale build/lib?)" for name in sorted(shipped - source)]
    found += [f"{name}: in {PACKAGE}/, not in the wheel" for name in sorted(source - shipped)]
    return found


def main(argv: List[str]) -> int:
    if not argv:
        print(__doc__.strip())
        return 2
    failed = False
    for wheel in argv:
        found = problems(Path(wheel))
        for problem in found:
            print(f"{wheel}: {problem}")
        failed = failed or bool(found)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
