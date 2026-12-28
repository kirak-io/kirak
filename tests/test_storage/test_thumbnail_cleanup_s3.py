# SPDX-License-Identifier: Apache-2.0
"""Thumbnail cleanup on the S3 provider, run against an in-memory S3 behind the client's
httpx transport (no network).

The S3-compatible types (wasabi, r2, spaces, cubbit, ovh, b2) subclass AwsS3Provider and
override only their endpoint and region setup, so upload, list and delete run this code.
"""
import io
from unittest.mock import MagicMock
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from PIL import Image

from kirak.core.manifest import StorageManifest
from kirak.storage.services.s3 import AwsS3Provider
from kirak.storage.storage import Storage
from tests.aws_fake import s3_listing

pytestmark = pytest.mark.usefixtures("as_system")

BUCKET = "assets"


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), color=(100, 150, 200)).save(buf, format="JPEG")
    return buf.getvalue()


class InMemoryS3:
    """One bucket's keys, for PutObject, DeleteObject and ListObjectsV2 (prefix only, one page).
    moto cannot stand in here: it patches botocore, and Kirak's AwsClient sends through httpx."""

    def __init__(self):
        self.keys = set()

    def _key(self, request: httpx.Request) -> str:
        path = unquote(request.url.path).lstrip("/")
        if not request.url.host.startswith(f"{BUCKET}."):
            path = path.removeprefix(f"{BUCKET}/")
        return path

    def handler(self, request: httpx.Request) -> httpx.Response:
        key = self._key(request)
        if request.method == "PUT":
            self.keys.add(key)
            return httpx.Response(200)
        if request.method == "DELETE":
            self.keys.discard(key)
            return httpx.Response(204)
        query = parse_qs(request.url.query.decode())
        assert request.method == "GET" and query.get("list-type") == ["2"], f"unexpected call: {request}"
        prefix = query.get("prefix", [""])[0]
        listing = s3_listing([(k, 1) for k in sorted(self.keys) if k.startswith(prefix)])
        return httpx.Response(200, content=listing.encode())


@pytest.fixture()
def s3_storage(aws_env):
    provider = AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "aws_region": "us-east-1",
                              "access_key": "AKIDEXAMPLE", "secret_key": "secret"})
    s3 = InMemoryS3()
    provider._client._transport = httpx.MockTransport(s3.handler)
    s = Storage()
    s._config = StorageManifest()
    s._get_provider = MagicMock(return_value=provider)
    yield s, s3


def _keys(s3: InMemoryS3) -> set:
    return set(s3.keys)


class TestS3ThumbnailCleanup:
    async def test_delete_removes_custom_size_variants(self, s3_storage):
        storage, provider = s3_storage
        await storage.upload_image({
            "file": _jpeg(), "filename": "me.jpg", "path": "images/avatars/me.jpg",
            "thumbnails": [{"name": "banner_custom", "width": 80, "height": 20}],
        })
        assert _keys(provider) == {
            "images/avatars/me.jpg",
            "images/avatars/thumbnails/me/banner_custom.jpg",
        }

        await storage.delete({"path": "images/avatars/me.jpg", "with_thumbnails": True})

        assert _keys(provider) == set()

    async def test_delete_leaves_a_sibling_image_untouched(self, s3_storage):
        storage, provider = s3_storage
        for name in ("me", "me2"):
            await storage.upload_image({
                "file": _jpeg(), "filename": f"{name}.jpg", "path": f"images/{name}.jpg",
                "thumbnails": [{"name": "sm", "width": 80, "height": 80}],
            })

        await storage.delete({"path": "images/me.jpg", "with_thumbnails": True})

        assert _keys(provider) == {
            "images/me2.jpg",
            "images/thumbnails/me2/sm.jpg",
        }
