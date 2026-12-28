# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from kirak.__version__ import __version__
from kirak.cli.deploy.allowlist import bundled_files
from kirak.core.problems import Problem

# Studio's upload limit, for when Studio did not name its own
# (`max_upload_bytes` in its version answer): the version check was skipped or could not read it
MAX_UPLOAD_BYTES = 30 * 1024 * 1024
_LARGEST_SHOWN = 5

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _compute_bundle_hash(files: Dict[str, str]) -> str:
    lines = "\n".join(f"{p}:{s}" for p, s in sorted(files.items()))
    return hashlib.sha256(lines.encode("ascii")).hexdigest()


def build_bundle(
    root: Path,
    project_id: Optional[str] = None,
    parent_version: Optional[str] = None,
    git_meta: Optional[dict] = None,
    max_upload_bytes: Optional[int] = None,
) -> Tuple[Path, Dict[str, Any], List[Problem]]:
    problems: List[Problem] = []
    files: Dict[str, str] = {}

    for entry in sorted(bundled_files(root), key=lambda p: p.relative_to(root).as_posix()):
        files[entry.relative_to(root).as_posix()] = _sha256_file(entry)

    sorted_files = dict(sorted(files.items()))
    bundle_hash = _compute_bundle_hash(sorted_files)

    manifest: Dict[str, Any] = {
        "format": "kirak-bundle-v1",
        "kirak_version": __version__,
        "cli_version": __version__,
        "bundle_hash": bundle_hash,
        "project_id": project_id,
        "parent_version": parent_version,
        "git": git_meta,
        "files": sorted_files,
    }
    manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")

    tmp_dir = Path(tempfile.mkdtemp())
    tarball_path = tmp_dir / "bundle.tar.gz"

    try:
        with tarfile.open(tarball_path, "w:gz") as tar:
            manifest_info = tarfile.TarInfo(name="manifest.json")
            manifest_info.size = len(manifest_bytes)
            manifest_info.mtime = 0
            tar.addfile(manifest_info, io.BytesIO(manifest_bytes))

            for rel_posix in sorted(files.keys()):
                abs_path = root / Path(rel_posix.replace("/", os.sep))
                info = tar.gettarinfo(str(abs_path), arcname=rel_posix)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with open(abs_path, "rb") as f:
                    tar.addfile(info, f)
    except BaseException:
        discard_bundle(tarball_path)
        raise

    size = tarball_path.stat().st_size
    limit = max_upload_bytes or MAX_UPLOAD_BYTES
    if size > limit:
        from kirak.cli.deploy import errors

        message = (f"The bundle is {errors.megabytes(size)} compressed; Kirak Studio takes up to "
                   f"{errors.megabytes(limit)}. Nothing was uploaded.")
        problems.append(errors.too_large(errors.BUNDLE_TOO_LARGE, message, largest_parts(root, files)))
    return tarball_path, manifest, problems


def largest_parts(root: Path, files: Iterable[str]) -> List[Tuple[str, int]]:
    """The bundled top-level files and folders (a folder by its bundled files' total), largest first, with their
    uncompressed sizes: what to move or delete when the bundle is too large."""
    sizes: Dict[str, int] = {}
    for rel_posix in files:
        top, nested, _rest = rel_posix.partition("/")
        name = top + "/" if nested else top
        sizes[name] = sizes.get(name, 0) + (root / Path(rel_posix.replace("/", os.sep))).stat().st_size
    return sorted(sizes.items(), key=lambda item: item[1], reverse=True)[:_LARGEST_SHOWN]


def discard_bundle(bundle_path: Path) -> None:
    """Remove the temporary folder build_bundle made for this bundle."""
    # Best effort: a temporary folder left behind must not fail a deploy that is done with it
    shutil.rmtree(bundle_path.parent, ignore_errors=True)
