# SPDX-License-Identifier: Apache-2.0
"""Deleting an image removes every thumbnail it has, including custom sizes."""
import io
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image

from kirak.core.exceptions import KirakException
from kirak.core.manifest import StorageManifest
from kirak.storage.services.local import LocalProvider
from kirak.storage.storage import Storage

pytestmark = pytest.mark.usefixtures("as_system")


def _jpeg(width=400, height=300) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(100, 150, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _files(root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.fixture()
def upload_root(tmp_path: Path) -> Path:
    return tmp_path / "uploads"


@pytest.fixture()
def storage(upload_root: Path) -> Storage:
    s = Storage()
    s._config = StorageManifest()
    provider = LocalProvider({"upload_dir": str(upload_root), "visibility": "public"})
    s._get_provider = MagicMock(return_value=provider)
    return s


class TestCustomThumbnailCleanup:
    async def test_delete_removes_custom_size_variants(self, storage, upload_root):
        await storage.upload_image({
            "file": _jpeg(), "filename": "me.jpg", "path": "images/avatars/me.jpg",
            "thumbnails": [{"name": "banner_custom", "width": 80, "height": 20}],
        })
        assert _files(upload_root) == {
            "images/avatars/me.jpg",
            "images/avatars/thumbnails/me/banner_custom.jpg",
        }

        await storage.delete({"path": "images/avatars/me.jpg", "with_thumbnails": True})

        assert _files(upload_root) == set()

    async def test_delete_leaves_a_sibling_image_untouched(self, storage, upload_root):
        for name in ("me", "me2"):
            await storage.upload_image({
                "file": _jpeg(), "filename": f"{name}.jpg", "path": f"images/{name}.jpg",
                "thumbnails": [{"name": "sm", "width": 80, "height": 80}],
            })

        await storage.delete({"path": "images/me.jpg", "with_thumbnails": True})

        assert _files(upload_root) == {
            "images/me2.jpg",
            "images/thumbnails/me2/sm.jpg",
        }


class TestThumbnailNames:
    @pytest.mark.parametrize("name", ["../evil", "a/b", "sm.x", "", "a b"])
    async def test_unsafe_name_is_refused_before_anything_is_stored(self, storage, upload_root, name):
        with pytest.raises(KirakException) as ei:
            await storage.upload_image({
                "file": _jpeg(), "filename": "me.jpg", "path": "images/me.jpg",
                "thumbnails": [{"name": name, "width": 80, "height": 80}],
            })
        assert ei.value.code == "VALIDATION_ERROR"
        assert _files(upload_root) == set()
