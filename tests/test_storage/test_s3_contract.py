# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The S3 storage contract: what an app and AWS see from the
S3-type providers, pinned on today's boto3 code so Kirak's own AWS client must give the same.

Every provider is pointed at a local stand-in for AWS (tests/aws_fake.py) over HTTP, so nothing
here depends on which client sends the requests.
"""
import hashlib
from unittest.mock import MagicMock

import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import StorageManifest
from kirak.storage.services.r2 import R2Provider
from kirak.storage.services.s3 import AwsS3Provider
from kirak.storage.services.spaces import SpacesProvider
from kirak.storage.storage import Storage
from tests.aws_fake import (
    ACCESS_KEY,
    SECRET_KEY,
    closed_port_url,
    s3_error,
    s3_list,
    verify_presigned_url,
)

BUCKET = "assets"
REGION = "eu-west-1"
KEYS = {"access_key": ACCESS_KEY, "secret_key": SECRET_KEY}


def _aws(fake, **config):
    """An AWS S3 instance sent to the fake through AWS_ENDPOINT_URL_S3 (path-style, as botocore
    addresses any custom endpoint)."""
    if config.pop("_env", True):
        fake.env.setenv("AWS_ENDPOINT_URL_S3", fake.url)
    return AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "aws_region": REGION, **KEYS, **config})


def _setenv(fake, **variables):
    for name, value in variables.items():
        fake.env.setenv(name, value)


def _storage(provider):
    s = Storage()
    s._get_provider = MagicMock(return_value=provider)
    s._config = StorageManifest()
    return s


class TestUpload:
    async def test_the_request_aws_receives(self, fake_aws):
        url = await _aws(fake_aws).upload(b"hello world", "/files/a b+c.txt", "text/plain")
        (r,) = fake_aws.received
        assert (r.method, r.path) == ("PUT", f"/{BUCKET}/files/a%20b%2Bc.txt")
        assert r.signature_ok is True
        assert (r.access_key, r.region, r.service) == (ACCESS_KEY, REGION, "s3")
        assert r.headers["content-type"] == "text/plain"
        assert "x-amz-acl" not in r.headers
        # Over plain http botocore 1.44 sends the body as it is, its SHA-256 and a CRC32 header,
        # all signed (over https: aws-chunked with a CRC32 trailer, pinned by the parity tests).
        assert "content-encoding" not in r.headers
        assert r.headers["content-length"] == "11"
        assert r.headers["x-amz-content-sha256"] == hashlib.sha256(b"hello world").hexdigest()
        assert r.headers["x-amz-sdk-checksum-algorithm"] == "CRC32"
        assert r.headers["x-amz-checksum-crc32"] == "DUoRhQ=="
        signed = r.headers["authorization"].split("SignedHeaders=")[1].split(",")[0].split(";")
        assert {"x-amz-checksum-crc32", "x-amz-sdk-checksum-algorithm", "x-amz-content-sha256"} <= set(signed)
        assert r.body == b"hello world" and r.crc32_ok()
        assert "amz-sdk-invocation-id" in r.headers
        assert r.headers["amz-sdk-request"] == "attempt=1; max=3"
        # a private instance returns a presigned URL
        assert url.startswith(f"{fake_aws.url}/{BUCKET}/files/a%20b%2Bc.txt?")
        signed = verify_presigned_url(url)
        assert signed["ok"] and signed["expires"] == "3600" and signed["scope"].endswith(f"/{REGION}/s3/aws4_request")

    async def test_an_empty_file(self, fake_aws):
        await _aws(fake_aws).upload(b"", "files/empty.txt", "text/plain")
        (r,) = fake_aws.received
        assert r.headers["x-amz-checksum-crc32"] == "AAAAAA=="
        assert r.body == b"" and r.crc32_ok() and r.signature_ok

    async def test_acl_and_the_public_url(self, fake_aws):
        url = await _aws(fake_aws, acl="public-read", visibility="public").upload(b"x", "files/a.txt", "text/plain")
        assert fake_aws.received[0].headers["x-amz-acl"] == "public-read"
        assert url == f"https://{BUCKET}.s3.{REGION}.amazonaws.com/files/a.txt"

    async def test_spaces_sends_its_default_acl(self, fake_aws):
        provider = SpacesProvider({"name": "main", "aws_bucket": BUCKET, "aws_region": "fra1",
                                   "endpoint_url": fake_aws.url, **KEYS})
        await provider.upload(b"x", "files/a.txt", "text/plain")
        (r,) = fake_aws.received
        assert r.headers["x-amz-acl"] == "public-read"
        assert (r.path, r.region, r.signature_ok) == (f"/{BUCKET}/files/a.txt", "fra1", True)

    async def test_r2_signs_for_region_auto(self, fake_aws):
        provider = R2Provider({"name": "main", "aws_bucket": BUCKET, "account_id": "0" * 32,
                               "endpoint_url": fake_aws.url, **KEYS})
        await provider.upload(b"x", "files/a.txt", "text/plain")
        (r,) = fake_aws.received
        assert (r.path, r.region, r.signature_ok) == (f"/{BUCKET}/files/a.txt", "auto", True)


class TestUrls:
    async def test_presigned_url_with_expires(self, fake_aws):
        url = await _aws(fake_aws, visibility="public").get_url("files/a b.txt", expires=60)
        assert url.startswith(f"{fake_aws.url}/{BUCKET}/files/a%20b.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256&")
        signed = verify_presigned_url(url)
        assert signed["ok"] and signed["expires"] == "60" and signed["token"] is None
        assert fake_aws.received == []  # presigning sends nothing

    async def test_presigned_url_carries_the_session_token(self, fake_aws):
        _setenv(fake_aws, AWS_ACCESS_KEY_ID="ASIATEMP", AWS_SECRET_ACCESS_KEY=SECRET_KEY,
                AWS_SESSION_TOKEN="token/with+chars=")
        provider = _aws(fake_aws, access_key=None, secret_key=None)
        signed = verify_presigned_url(await provider.get_url("a.txt", expires=60))
        assert signed["ok"] and signed["access_key"] == "ASIATEMP" and signed["token"] == "token/with+chars="

    async def test_public_urls(self, fake_aws):
        assert await _aws(fake_aws, visibility="public").get_url("/files/a.txt") == \
            f"https://{BUCKET}.s3.{REGION}.amazonaws.com/files/a.txt"
        assert await _aws(fake_aws, visibility="public", public_url="https://cdn.example.com/").get_url("files/a.txt") == \
            "https://cdn.example.com/files/a.txt"

    async def test_the_default_aws_presigned_url(self, aws_env):
        """No endpoint override: the URL botocore builds for AWS itself, verified offline."""
        provider = _aws(None, _env=False, aws_region="us-east-1")
        url = await provider.get_url("files/a.txt", expires=60)
        assert url.startswith(f"https://{BUCKET}.s3.amazonaws.com/files/a.txt?X-Amz-Algorithm=AWS4-HMAC-SHA256&")
        assert verify_presigned_url(url)["ok"]

    async def test_outside_us_east_1_presigned_urls_use_the_global_host(self, aws_env):
        url = await _aws(None, _env=False, aws_region="eu-west-2").get_url("files/a.txt", expires=60)
        assert url.startswith(f"https://{BUCKET}.s3.amazonaws.com/files/a.txt?")
        signed = verify_presigned_url(url)
        assert signed["ok"] and signed["scope"].endswith("/eu-west-2/s3/aws4_request")


class TestList:
    async def test_pages_and_decoded_keys(self, fake_aws):
        fake_aws.reply(200, s3_list([("dir/a%20b%2Bc.txt", 5, "2026-12-04T10:00:00.000Z")],
                                    prefix="dir%2F", next_token="tok1"))
        fake_aws.reply(200, s3_list([("dir/sp+ace.txt", 7, "2026-12-04T10:00:00.123Z")], prefix="dir%2F"))
        files = await _aws(fake_aws, visibility="public").list_files("/dir/")
        assert files == [
            {"path": "dir/a b+c.txt", "size": 5, "url": f"https://{BUCKET}.s3.{REGION}.amazonaws.com/dir/a b+c.txt",
             "last_modified": "2026-12-04T10:00:00+00:00"},
            {"path": "dir/sp ace.txt", "size": 7, "url": f"https://{BUCKET}.s3.{REGION}.amazonaws.com/dir/sp ace.txt",
             "last_modified": "2026-12-04T10:00:00.123000+00:00"},
        ]
        first, second = fake_aws.received
        assert (first.method, first.path) == ("GET", f"/{BUCKET}")
        assert first.query == [("list-type", "2"), ("prefix", "dir/"), ("encoding-type", "url")]
        assert dict(second.query)["continuation-token"] == "tok1"
        assert first.signature_ok and second.signature_ok


class TestDelete:
    async def test_the_request(self, fake_aws):
        fake_aws.reply(204)
        assert await _aws(fake_aws).delete("/files/a.txt") is True
        (r,) = fake_aws.received
        assert (r.method, r.path, r.signature_ok) == ("DELETE", f"/{BUCKET}/files/a.txt", True)


@pytest.mark.usefixtures("as_system")
class TestErrors:
    """Through the storage module (kirak.storage.*), as an app sees them."""

    @pytest.mark.parametrize("status,code,kind,http", [
        (403, "InvalidAccessKeyId", "unavailable", 502),
        (403, "SignatureDoesNotMatch", "unavailable", 502),
        (403, "AccessDenied", "unavailable", 502),
        (404, "NoSuchBucket", "unavailable", 502),
        (400, "InvalidArgument", "rejected", 400),
        (400, "EntityTooLarge", "rejected", 400),
    ])
    async def test_an_aws_error_code(self, fake_aws, status, code, kind, http):
        fake_aws.reply(status, s3_error(code, "message from AWS"))
        with pytest.raises(KirakException) as ei:
            await _storage(_aws(fake_aws)).upload_file({"file": b"hello", "path": "a/x.txt", "filename": "x.txt"})
        assert (ei.value.code, ei.value.status_code) == ("STORAGE_ERROR", http)
        assert ei.value.details == {"kind": kind, "reason": f"File upload failed: S3 answered {code}",
                                    "provider": "main", "provider_code": code}

    async def test_an_error_without_a_body_uses_the_status(self, fake_aws):
        fake_aws.reply(403, b"")
        with pytest.raises(KirakException) as ei:
            await _storage(_aws(fake_aws)).delete({"path": "a/x.txt"})
        assert ei.value.details == {"kind": "unavailable", "reason": "Failed to delete file: S3 answered 403",
                                    "provider": "main", "provider_code": "403"}

    async def test_server_errors_are_retried_three_attempts_in_all(self, fake_aws):
        for _ in range(3):
            fake_aws.reply(500, s3_error("InternalError", "We encountered an internal error"))
        with pytest.raises(KirakException) as ei:
            await _storage(_aws(fake_aws)).list({"prefix": "a/"})
        assert len(fake_aws.received) == 3
        assert ei.value.details == {"kind": "unavailable", "reason": "Failed to list files: S3 answered InternalError",
                                    "provider": "main", "provider_code": "InternalError"}
        assert [r.headers["amz-sdk-request"].split("; ", 1)[-1] if "ttl=" in r.headers["amz-sdk-request"]
                else r.headers["amz-sdk-request"] for r in fake_aws.received] == \
            ["attempt=1; max=3", "attempt=2; max=3", "attempt=3; max=3"]

    async def test_a_retry_that_succeeds(self, fake_aws):
        fake_aws.reply(503, s3_error("ServiceUnavailable", "Please reduce your request rate"))
        fake_aws.reply(204)
        assert await _aws(fake_aws).delete("a.txt") is True
        assert len(fake_aws.received) == 2

    async def test_a_dropped_connection_is_unavailable(self, fake_aws):
        for _ in range(3):
            fake_aws.reply(drop=True)
        with pytest.raises(KirakException) as ei:
            await _storage(_aws(fake_aws)).list({"prefix": "a/"})
        assert len(fake_aws.received) == 3
        assert ei.value.details == {"kind": "unavailable", "reason": "Failed to list files", "provider": "main"}

    async def test_an_unreachable_endpoint_is_unavailable(self, aws_env):
        provider = AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "aws_region": REGION,
                                  "endpoint_url": closed_port_url(), **KEYS})
        with pytest.raises(KirakException) as ei:
            await _storage(provider).list({"prefix": "a/"})
        assert (ei.value.status_code, ei.value.details) == (
            502, {"kind": "unavailable", "reason": "Failed to list files", "provider": "main"})

    async def test_an_empty_key_is_refused_before_sending(self, fake_aws):
        provider = _aws(fake_aws)
        with pytest.raises(Exception) as ei:
            await provider.delete("")
        assert str(ei.value) == "Parameter validation failed:\nInvalid length for parameter Key, value: 0, valid min length: 1"
        assert type(ei.value).__name__ == "ParamValidationError"
        assert provider.error_kind(ei.value) == "unavailable" and provider.error_code(ei.value) is None
        assert fake_aws.received == []

    def test_a_malformed_region_is_a_configuration_error(self, aws_env):
        with pytest.raises(ConfigurationError, match="has aws_region 'eu west 1', which is not a region name"):
            _aws(None, _env=False, aws_region="eu west 1")


class TestRegionRedirect:
    async def test_a_wrong_region_is_followed(self, fake_aws):
        fake_aws.reply(301, '<?xml version="1.0" encoding="UTF-8"?><Error><Code>PermanentRedirect</Code>'
                            "<Message>The bucket you are attempting to access must be addressed using the "
                            "specified endpoint.</Message></Error>", {"x-amz-bucket-region": "eu-west-2"})
        fake_aws.reply(204)
        assert await _aws(fake_aws).delete("a.txt") is True
        first, second = fake_aws.received
        assert (first.region, second.region) == (REGION, "eu-west-2")
        assert second.signature_ok


@pytest.mark.usefixtures("as_system")
class TestCredentials:
    async def test_keys_from_the_environment(self, fake_aws):
        _setenv(fake_aws, AWS_ACCESS_KEY_ID="AKIDFROMENV", AWS_SECRET_ACCESS_KEY=SECRET_KEY,
                AWS_SESSION_TOKEN="session-token")
        fake_aws.reply(204)
        await _aws(fake_aws, access_key=None, secret_key=None).delete("a.txt")
        (r,) = fake_aws.received
        assert (r.access_key, r.signature_ok) == ("AKIDFROMENV", True)
        assert r.headers["x-amz-security-token"] == "session-token"
        assert "x-amz-security-token" in r.headers["authorization"]

    async def test_keys_from_a_profile_in_the_credentials_file(self, fake_aws, tmp_path):
        path = tmp_path / "credentials"
        path.write_text(f"[default]\naws_access_key_id = AKIDDEFAULT\naws_secret_access_key = x\n"
                        f"[other]\naws_access_key_id = AKIDOTHER\naws_secret_access_key = {SECRET_KEY}\n")
        _setenv(fake_aws, AWS_SHARED_CREDENTIALS_FILE=str(path), AWS_PROFILE="other")
        fake_aws.reply(204)
        await _aws(fake_aws, access_key=None, secret_key=None).delete("a.txt")
        assert (fake_aws.received[0].access_key, fake_aws.received[0].signature_ok) == ("AKIDOTHER", True)

    async def test_the_environment_wins_over_a_profile(self, fake_aws, tmp_path):
        path = tmp_path / "credentials"
        path.write_text("[default]\naws_access_key_id = AKIDPROFILE\naws_secret_access_key = x\n")
        _setenv(fake_aws, AWS_SHARED_CREDENTIALS_FILE=str(path), AWS_ACCESS_KEY_ID="AKIDENV",
                AWS_SECRET_ACCESS_KEY=SECRET_KEY)
        fake_aws.reply(204)
        await _aws(fake_aws, access_key=None, secret_key=None).delete("a.txt")
        assert fake_aws.received[0].access_key == "AKIDENV"

    async def test_no_credentials_anywhere(self, fake_aws):
        provider = _aws(fake_aws, access_key=None, secret_key=None)
        with pytest.raises(Exception) as ei:
            await provider.delete("a.txt")
        assert (type(ei.value).__name__, str(ei.value)) == ("NoCredentialsError", "Unable to locate credentials")
        assert provider.error_kind(ei.value) == "unavailable"
        with pytest.raises(KirakException) as ei:
            await _storage(provider).delete({"path": "a.txt"})
        assert ei.value.details == {"kind": "unavailable", "reason": "Failed to delete file", "provider": "main"}
        assert fake_aws.received == []

    def test_half_a_key_pair_is_a_configuration_error(self, aws_env):
        with pytest.raises(ConfigurationError, match="secret_key"):
            AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "access_key": ACCESS_KEY})


class TestCheck:
    async def test_write_check_lists_puts_and_deletes(self, fake_aws):
        fake_aws.reply(200, s3_list([]))
        fake_aws.reply(200)
        fake_aws.reply(204)
        result = await _aws(fake_aws).check(write=True)
        assert (result.status, result.message, result.detail) == (
            pc.OK, f"The bucket '{BUCKET}' can be listed and written to", {"bucket": BUCKET})
        listing, put, delete = fake_aws.received
        assert dict(listing.query) == {"list-type": "2", "max-keys": "1", "encoding-type": "url"}
        assert put.method == "PUT" and put.path.startswith(f"/{BUCKET}/.kirak-check-") and put.body == b"kirak check"
        assert (delete.method, delete.path) == ("DELETE", put.path)

    async def test_read_only_check(self, fake_aws):
        fake_aws.reply(200, s3_list([]))
        result = await _aws(fake_aws).check()
        assert (result.status, result.message) == (pc.OK, f"The bucket '{BUCKET}' can be listed")
        assert len(fake_aws.received) == 1

    @pytest.mark.parametrize("status,code,check_code,message", [
        (403, "InvalidAccessKeyId", pc.CREDENTIALS_INVALID, "S3 rejected the credentials (InvalidAccessKeyId)"),
        (403, "AccessDenied", pc.PERMISSION_DENIED, f"S3 refused access to bucket '{BUCKET}' (AccessDenied)"),
        (404, "NoSuchBucket", pc.RESOURCE_NOT_FOUND, f"S3: bucket '{BUCKET}' does not exist (NoSuchBucket)"),
        (400, "InvalidRequest", pc.CHECK_INCONCLUSIVE, "S3 answered InvalidRequest"),
    ])
    async def test_failures(self, fake_aws, status, code, check_code, message):
        fake_aws.reply(status, s3_error(code, "m"))
        result = await _aws(fake_aws).check()
        assert (result.code, result.message, result.detail) == (check_code, message, {"provider_code": code})

    async def test_no_credentials(self, fake_aws):
        result = await _aws(fake_aws, access_key=None, secret_key=None).check()
        assert result.code == pc.CREDENTIALS_MISSING
        assert result.message.startswith("No access key set, and ")

    async def test_unreachable(self, aws_env):
        url = closed_port_url()
        provider = AwsS3Provider({"name": "main", "aws_bucket": BUCKET, "aws_region": REGION, "endpoint_url": url, **KEYS})
        result = await provider.check()
        assert result.code == pc.PROVIDER_UNREACHABLE
        assert result.message == (f'Could not reach S3: Could not connect to the endpoint URL: '
                                  f'"{url}/{BUCKET}?list-type=2&max-keys=1&encoding-type=url"')
