# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Credential checks of the storage providers. S3 answers through httpx.MockTransport; no
network is used."""
import httpx
import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError
from kirak.storage.services.local import LocalProvider
from kirak.storage.services.s3 import AwsS3Provider
from kirak.storage.services.wasabi import WasabiProvider
from tests.aws_fake import mock_client, s3_listing

BUCKET = "assets"
SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


def _s3(cls=AwsS3Provider, **config):
    return cls({"name": "main", "aws_bucket": BUCKET, "access_key": "AKIDEXAMPLE", "secret_key": SECRET, **config})


@pytest.mark.usefixtures("aws_env")
class TestS3:
    async def test_ok_lists_one_object_and_writes_nothing(self):
        provider = _s3()
        mock = mock_client(provider._client, [(200, {}, s3_listing([]))])
        result = await provider.check()
        assert [(r.method, r.url.params.get("max-keys")) for r in mock.requests] == [("GET", "1")]
        assert (result.status, result.detail) == (pc.OK, {"bucket": BUCKET})

    async def test_write_puts_and_deletes_one_object(self):
        provider = _s3()
        mock = mock_client(provider._client, [(200, {}, s3_listing([]))])
        result = await provider.check(write=True)
        listed, put, deleted = mock.requests
        assert (put.method, put.headers["x-amz-decoded-content-length"], deleted.method) == ("PUT", "11", "DELETE")
        assert b"kirak check" in put.content  # aws-chunked over https
        assert put.url.path == deleted.url.path and ".kirak-check-" in put.url.path
        assert result.status == pc.OK
        assert "written" in result.message

    @pytest.mark.parametrize("code,expected", [
        ("InvalidAccessKeyId", pc.CREDENTIALS_INVALID),
        ("SignatureDoesNotMatch", pc.CREDENTIALS_INVALID),
        ("AccessDenied", pc.PERMISSION_DENIED),
        ("NoSuchBucket", pc.RESOURCE_NOT_FOUND),
    ])
    async def test_aws_errors(self, code, expected):
        provider = _s3()
        mock_client(provider._client, [(403, {}, f"<Error><Code>{code}</Code><Message>echo {SECRET}</Message></Error>")])
        result = await provider.check()
        assert (result.status, result.code) == (pc.FAILED, expected)
        assert SECRET not in repr(result)

    async def test_write_denied(self):
        provider = _s3()
        mock_client(provider._client, [(200, {}, s3_listing([])),
                                       (403, {}, "<Error><Code>AccessDenied</Code><Message>no</Message></Error>")])
        result = await provider.check(write=True)
        assert result.code == pc.PERMISSION_DENIED

    async def test_no_credentials_anywhere(self, monkeypatch):
        provider = _s3(access_key=None, secret_key=None)  # aws_env: no keys anywhere
        mock_client(provider._client)
        assert (await provider.check()).code == pc.CREDENTIALS_MISSING

    async def test_unreachable_endpoint(self, monkeypatch):
        provider = _s3(endpoint_url="https://minio.invalid")

        def refuse(request):
            raise httpx.ConnectError("refused", request=request)
        provider._client._transport = httpx.MockTransport(refuse)
        assert (await provider.check()).code == pc.PROVIDER_UNREACHABLE

    @pytest.mark.parametrize("missing", ["access_key", "secret_key"])
    def test_half_a_key_pair_is_refused_when_built(self, missing):
        # Before check() can run: callers report a ConfigurationError as credentials_missing.
        with pytest.raises(ConfigurationError, match=f"missing: {missing}"):
            _s3(**{missing: None})

    async def test_offline_only(self):
        result = await _s3().check(live=False)
        assert (result.status, result.layer) == (pc.OK, pc.OFFLINE)

    async def test_wasabi_uses_the_same_check(self):
        provider = _s3(WasabiProvider)
        mock_client(provider._client, [(200, {}, s3_listing([]))])
        assert (await provider.check()).status == pc.OK

    async def test_messages_name_the_provider(self):
        provider = _s3(WasabiProvider)
        mock_client(provider._client, [(403, {}, "<Error><Code>InvalidAccessKeyId</Code><Message>x</Message></Error>")])
        result = await provider.check()
        assert result.message.startswith("Wasabi rejected the credentials")


class TestLocal:
    async def test_existing_directory(self, tmp_path):
        result = await LocalProvider({"upload_dir": str(tmp_path)}).check()
        assert result.status == pc.OK

    async def test_write_leaves_nothing_behind(self, tmp_path):
        result = await LocalProvider({"upload_dir": str(tmp_path)}).check(write=True)
        assert result.status == pc.OK
        assert list(tmp_path.iterdir()) == []

    async def test_missing_directory_that_can_be_created(self, tmp_path):
        target = tmp_path / "media" / "uploads"
        result = await LocalProvider({"upload_dir": str(target)}).check(write=True)
        assert result.status == pc.OK
        assert "will be created" in result.message
        assert not target.exists()

    async def test_a_file_where_the_directory_should_be(self, tmp_path):
        target = tmp_path / "media"
        target.write_text("not a directory")
        result = await LocalProvider({"upload_dir": str(target)}).check()
        assert (result.status, result.code) == (pc.FAILED, pc.RESOURCE_NOT_FOUND)
