# SPDX-License-Identifier: Apache-2.0
"""AwsS3Provider operations, answered through httpx.MockTransport; no network is used. The
requests themselves are compared with botocore's in test_s3_parity.py."""
import asyncio
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from kirak.core.exceptions import ConfigurationError
from kirak.storage.services.s3 import AwsS3Provider
from tests.aws_fake import mock_client, s3_listing

BUCKET = "assets"
MODIFIED = datetime(2026, 9, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated(aws_env):
    pass


def _s3(**config):
    return AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "aws_region": "eu-west-1",
                          "access_key": "AKIDEXAMPLE", "secret_key": "secret", **config})


class TestUpload:
    async def test_no_acl_is_sent_by_default(self):
        provider = _s3(visibility="public")
        mock = mock_client(provider._client)
        url = await provider.upload(b"hi", "/files/a.txt", "text/plain")
        (request,) = mock.requests
        assert (request.method, request.url.path) == ("PUT", "/files/a.txt")
        assert request.headers["content-type"] == "text/plain"
        assert "x-amz-acl" not in request.headers
        assert url == f"https://{BUCKET}.s3.eu-west-1.amazonaws.com/files/a.txt"

    async def test_upload_returns_presigned_url_when_private(self):
        provider = _s3()  # private by default
        mock_client(provider._client)
        url = await provider.upload(b"hi", "/files/a.txt", "text/plain")
        assert "X-Amz-Signature=" in url

    async def test_acl_is_sent_when_set(self):
        provider = _s3(acl="public-read")
        mock = mock_client(provider._client)
        await provider.upload(b"hi", "files/a.txt", "text/plain")
        assert mock.requests[0].headers["x-amz-acl"] == "public-read"

    def test_malformed_region_is_a_configuration_error(self):
        with pytest.raises(ConfigurationError, match="aws_region 'eu west 1'"):
            _s3(aws_region="eu west 1")

    def test_unknown_acl_is_refused(self):
        with pytest.raises(ConfigurationError, match="private, public-read"):
            _s3(acl="authenticated-read")

    async def test_calls_do_not_block_the_event_loop(self):
        """Two uploads are in flight at once: the client awaits the network, it does not block."""
        provider = _s3()
        both_arrived = asyncio.Event()
        arrived = []

        async def handler(request):
            arrived.append(request)
            if len(arrived) == 2:
                both_arrived.set()
            await asyncio.wait_for(both_arrived.wait(), timeout=5)
            return httpx.Response(200)

        provider._client._transport = httpx.MockTransport(handler)
        await asyncio.gather(provider.upload(b"a", "a.txt"), provider.delete("b.txt"))
        assert len(arrived) == 2


class TestUrls:
    async def test_public_url_replaces_the_bucket_url(self):
        provider = _s3(public_url="https://cdn.example.com/", endpoint_url="https://s3.example.com",
                       visibility="public")
        assert await provider.get_url("/images/a.jpg") == "https://cdn.example.com/images/a.jpg"

    async def test_custom_endpoint_without_public_url(self):
        provider = _s3(endpoint_url="https://s3.example.com/", visibility="public")
        assert await provider.get_url("images/a.jpg") == f"https://s3.example.com/{BUCKET}/images/a.jpg"

    async def test_presigned_url_ignores_public_url(self):
        provider = _s3(public_url="https://cdn.example.com")
        url = await provider.get_url("images/a.jpg", expires=60)
        assert url.startswith(f"https://{BUCKET}.s3.")
        assert "Signature=" in url

    @pytest.mark.parametrize("region", ["us-east-1", "eu-west-1"])
    async def test_presigned_url_uses_signature_v4(self, region):
        # S3 refuses V2 on buckets created since 2020.
        url = await _s3(aws_region=region).get_url("images/a.jpg", expires=60)
        assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url
        assert "AWSAccessKeyId=" not in url


class TestList:
    async def test_follows_every_page(self):
        provider = _s3(public_url="https://cdn.example.com", visibility="public")
        mock = mock_client(provider._client, [
            (200, {}, s3_listing([("a/1.jpg", 1)], truncated=True, token="t1")),
            (200, {}, s3_listing([("a/2.jpg", 2)])),
        ])
        files = await provider.list_files("/a/")
        queries = [dict(parse_qsl(urlsplit(str(r.url)).query, keep_blank_values=True)) for r in mock.requests]
        assert [q.get("prefix") for q in queries] == ["a/", "a/"]
        assert [q.get("continuation-token") for q in queries] == [None, "t1"]
        assert [(f["path"], f["size"], f["url"]) for f in files] == [
            ("a/1.jpg", 1, "https://cdn.example.com/a/1.jpg"),
            ("a/2.jpg", 2, "https://cdn.example.com/a/2.jpg"),
        ]
        assert files[0]["last_modified"] == MODIFIED.isoformat()

    async def test_keys_are_decoded(self):
        provider = _s3(public_url="https://cdn.example.com", visibility="public")
        mock_client(provider._client, [(200, {}, s3_listing([("a b+c/é.jpg", 3)]))])
        assert [f["path"] for f in await provider.list_files()] == ["a b+c/é.jpg"]

    async def test_milliseconds_are_kept(self):
        provider = _s3(public_url="https://cdn.example.com", visibility="public")
        mock_client(provider._client, [(200, {}, s3_listing([("a", 1)], modified="2026-12-04T10:00:00.123Z"))])
        assert (await provider.list_files())[0]["last_modified"] == "2026-12-04T10:00:00.123000+00:00"

    async def test_empty_prefix(self):
        provider = _s3()
        mock = mock_client(provider._client, [(200, {}, s3_listing([]))])
        assert await provider.list_files() == []
        assert dict(parse_qsl(urlsplit(str(mock.requests[0].url)).query, keep_blank_values=True))["prefix"] == ""
