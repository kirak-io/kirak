# SPDX-License-Identifier: Apache-2.0
"""The S3-compatible providers built on AwsS3Provider: Cloudflare R2, DigitalOcean Spaces,
Cubbit, OVHcloud and Backblaze B2, answered through httpx.MockTransport; no network is used."""
import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError
from kirak.core.providers import assert_provider_conforms
from kirak.storage.providers.base import StorageProvider
from kirak.storage.services.b2 import B2Provider
from kirak.storage.services.cubbit import CubbitProvider
from kirak.storage.services.ovh import OvhProvider
from kirak.storage.services.r2 import R2Provider
from kirak.storage.services.spaces import SpacesProvider
from tests.aws_fake import mock_client, s3_listing

BUCKET = "assets"
ACCOUNT = "0123456789abcdef0123456789abcdef"
KEYS = {"access_key": "AKIDEXAMPLE", "secret_key": "secret"}


def _r2(**config):
    return R2Provider({"name": "main", "aws_bucket": BUCKET, "account_id": ACCOUNT, **KEYS, **config})


def _spaces(**config):
    return SpacesProvider({"name": "main", "aws_bucket": BUCKET, "aws_region": "fra1", **KEYS, **config})


def _cubbit(**config):
    return CubbitProvider({"name": "main", "aws_bucket": BUCKET, **KEYS, **config})


def _ovh(**config):
    return OvhProvider({"name": "main", "aws_bucket": BUCKET, "aws_region": "gra", **KEYS, **config})


def _b2(**config):
    return B2Provider({"name": "main", "aws_bucket": BUCKET, "aws_region": "us-west-004", **KEYS, **config})


ACCESS_DENIED = (403, {}, "<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>")


@pytest.fixture(autouse=True)
def _isolated(aws_env):
    pass


def _endpoint(provider):
    return provider._client.config.endpoint_url


async def _upload(provider):
    """Upload a/b.jpg: (the URL returned, the PUT request sent)."""
    mock = mock_client(provider._client)
    url = await provider.upload(b"x", "a/b.jpg", "image/jpeg")
    (request,) = mock.requests
    assert (request.method, request.headers["content-type"]) == ("PUT", "image/jpeg")
    return url, request


@pytest.mark.parametrize("cls", [R2Provider, SpacesProvider, CubbitProvider, OvhProvider, B2Provider])
def test_conforms(cls):
    assert_provider_conforms(cls, StorageProvider)


@pytest.mark.parametrize("build", [_r2, _spaces, _cubbit, _ovh, _b2])
@pytest.mark.parametrize("missing", ["access_key", "secret_key"])
def test_keys_are_required(build, missing):
    # No AWS credential chain on these services.
    with pytest.raises(ConfigurationError, match=missing):
        build(**{"access_key": None, "secret_key": None})


@pytest.mark.parametrize("build,label", [(_r2, "Cloudflare R2"), (_spaces, "DigitalOcean Spaces"), (_cubbit, "Cubbit"),
                                         (_ovh, "OVHcloud Object Storage"), (_b2, "Backblaze B2")])
async def test_check_names_the_service(build, label):
    provider = build()
    mock_client(provider._client, [(200, {}, s3_listing([])), ACCESS_DENIED])
    assert (await provider.check()).status == pc.OK
    result = await provider.check()
    assert (result.code, result.message.split(" refused")[0]) == (pc.PERMISSION_DENIED, label)


@pytest.mark.parametrize("build", [_r2, _spaces, _cubbit, _ovh, _b2])
async def test_presigned_urls_use_signature_v4(build):
    # Without signature_version, boto3 chose the V2 query for some endpoints; Cubbit refuses it.
    url = await build().get_url("a/b.jpg", expires=60)
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url
    assert "AWSAccessKeyId=" not in url


async def test_two_instances_share_nothing():
    first = _r2(aws_bucket="one")
    second = _r2(aws_bucket="two", access_key="OTHER", secret_key="other-secret", jurisdiction="eu")
    assert first._client is not second._client
    assert (first.bucket, first.config["access_key"]) == ("one", "AKIDEXAMPLE")
    assert (second.bucket, second.config["access_key"]) == ("two", "OTHER")
    assert _endpoint(first) != _endpoint(second)


class TestR2:
    def test_endpoint_and_region(self):
        provider = _r2()
        assert _endpoint(provider) == f"https://{ACCOUNT}.r2.cloudflarestorage.com"
        assert provider.region == "auto"

    @pytest.mark.parametrize("jurisdiction,host", [("eu", ".eu"), ("fedramp", ".fedramp"), ("default", "")])
    def test_jurisdiction_endpoint(self, jurisdiction, host):
        assert _endpoint(_r2(jurisdiction=jurisdiction)) == f"https://{ACCOUNT}{host}.r2.cloudflarestorage.com"

    def test_endpoint_url_overrides(self):
        assert _endpoint(_r2(endpoint_url="https://r2.example.com")) == "https://r2.example.com"

    def test_unknown_jurisdiction(self):
        with pytest.raises(ConfigurationError, match="default, eu, fedramp"):
            _r2(jurisdiction="us")

    def test_account_id_is_required(self):
        with pytest.raises(ConfigurationError, match="account_id"):
            _r2(account_id=None)

    def test_acl_is_refused(self):
        with pytest.raises(ConfigurationError, match="no object ACLs"):
            _r2(acl="public-read")

    async def test_upload_returns_public_url(self):
        url, _ = await _upload(_r2(public_url="https://pub-abc.r2.dev", visibility="public"))
        assert url == "https://pub-abc.r2.dev/a/b.jpg"

    async def test_malformed_account_id_fails_offline(self):
        result = await _r2(account_id="not-an-account").check()
        assert (result.status, result.code, result.layer) == (pc.FAILED, pc.CREDENTIALS_MALFORMED, pc.OFFLINE)


class TestSpaces:
    def test_endpoint_from_region(self):
        assert _endpoint(_spaces()) == "https://fra1.digitaloceanspaces.com"

    def test_region_is_required(self):
        with pytest.raises(ConfigurationError, match="aws_region"):
            _spaces(aws_region=None)

    async def test_upload_with_public_acl_and_visibility(self):
        url, request = await _upload(_spaces(visibility="public"))
        assert request.headers["x-amz-acl"] == "public-read"
        assert url == f"https://{BUCKET}.fra1.digitaloceanspaces.com/a/b.jpg"

    async def test_private_acl_and_cdn_url(self):
        url, request = await _upload(_spaces(acl="private", visibility="public",
                                             public_url=f"https://{BUCKET}.fra1.cdn.digitaloceanspaces.com"))
        assert request.headers["x-amz-acl"] == "private"
        assert url == f"https://{BUCKET}.fra1.cdn.digitaloceanspaces.com/a/b.jpg"

    async def test_bad_region_fails_offline(self):
        result = await _spaces(aws_region="Frankfurt").check()
        assert (result.status, result.code) == (pc.FAILED, pc.CREDENTIALS_MALFORMED)


class TestCubbit:
    def test_defaults(self):
        provider = _cubbit()
        assert (_endpoint(provider), provider.region) == ("https://s3.cubbit.eu", "eu-west-1")
        assert provider.acl is None

    def test_custom_tenant(self):
        provider = _cubbit(endpoint_url="https://s3.acme.cubbit.eu")
        assert _endpoint(provider) == "https://s3.acme.cubbit.eu"


class TestOvh:
    def test_endpoint_from_region(self):
        assert _endpoint(_ovh(aws_region="eu-west-par")) == "https://s3.eu-west-par.io.cloud.ovh.net"

    def test_region_is_required(self):
        with pytest.raises(ConfigurationError, match="aws_region"):
            _ovh(aws_region=None)

    async def test_upload_returns_the_bucket_host_and_sends_no_acl_by_default(self):
        url, request = await _upload(_ovh(visibility="public"))
        assert "x-amz-acl" not in request.headers
        assert url == f"https://{BUCKET}.s3.gra.io.cloud.ovh.net/a/b.jpg"

    async def test_public_read_acl(self):
        _, request = await _upload(_ovh(acl="public-read"))
        assert request.headers["x-amz-acl"] == "public-read"

    async def test_bad_region_fails_offline(self):
        result = await _ovh(aws_region="GRA").check()
        assert (result.status, result.code) == (pc.FAILED, pc.CREDENTIALS_MALFORMED)


class TestB2:
    def test_endpoint_from_region(self):
        assert _endpoint(_b2()) == "https://s3.us-west-004.backblazeb2.com"

    def test_region_is_required(self):
        with pytest.raises(ConfigurationError, match="aws_region"):
            _b2(aws_region=None)

    def test_acl_is_refused(self):
        with pytest.raises(ConfigurationError, match="ACLs per bucket"):
            _b2(acl="public-read")

    async def test_upload_returns_the_path_style_url(self):
        url, _ = await _upload(_b2(visibility="public"))
        assert url == f"https://s3.us-west-004.backblazeb2.com/{BUCKET}/a/b.jpg"

    async def test_friendly_public_url(self):
        provider = _b2(public_url=f"https://f004.backblazeb2.com/file/{BUCKET}", visibility="public")
        assert await provider.get_url("a/b.jpg") == f"https://f004.backblazeb2.com/file/{BUCKET}/a/b.jpg"

    async def test_bad_region_fails_offline(self):
        result = await _b2(aws_region="uswest4").check()
        assert (result.status, result.code) == (pc.FAILED, pc.CREDENTIALS_MALFORMED)
