# SPDX-License-Identifier: Apache-2.0
"""GcsProvider. The SDK's network calls are replaced; signing with a generated service
account key is real (it is local)."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("google.cloud.storage")

import google.auth  # noqa: E402
import requests  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from google.api_core import exceptions as api  # noqa: E402
from google.auth import credentials as auth_credentials  # noqa: E402
from google.auth import exceptions as auth_exceptions  # noqa: E402
from google.cloud.storage import _signing  # noqa: E402

from kirak.core import provider_check as pc  # noqa: E402
from kirak.core.exceptions import ConfigurationError  # noqa: E402
from kirak.core.providers import assert_provider_conforms  # noqa: E402
from kirak.storage.providers.base import StorageProvider  # noqa: E402
from kirak.storage.services.gcs import GcsProvider  # noqa: E402

BUCKET = "assets"
SIGNER = "signer@proj.iam.gserviceaccount.com"


@pytest.fixture(scope="module")
def key_json():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
    return json.dumps({
        "type": "service_account", "project_id": "proj", "private_key_id": "k1", "private_key": pem,
        "client_email": "app@proj.iam.gserviceaccount.com", "client_id": "1",
        "token_uri": "https://oauth2.googleapis.com/token",
    })


class _Adc(auth_credentials.Credentials):
    """Application Default Credentials without a private key, as on Cloud Run or GKE."""

    def refresh(self, request):
        self.token = "adc-token"


@pytest.fixture
def adc(monkeypatch):
    monkeypatch.setattr(google.auth, "default", lambda scopes=None: (_Adc(), "adc-project"))


def _gcs(key_json, **config):
    return GcsProvider({"name": "main", "bucket": BUCKET, "credentials_json": key_json, **config})


def _raise(exc):
    def call(*args, **kwargs):
        raise exc
    return call


def test_conforms():
    assert_provider_conforms(GcsProvider, StorageProvider)


class TestCredentials:
    def test_key_gives_its_project(self, key_json):
        provider = _gcs(key_json)
        assert (provider._client.project, provider._signs_locally) == ("proj", True)

    def test_project_id_overrides(self, key_json):
        assert _gcs(key_json, project_id="other")._client.project == "other"

    def test_bucket_is_required(self, key_json):
        with pytest.raises(ConfigurationError, match="bucket"):
            _gcs(key_json, bucket=None)

    @pytest.mark.parametrize("bad", ["{not json", '{"type": "service_account"}', "[1, 2]"])
    def test_malformed_key_is_refused_without_quoting_it(self, bad):
        with pytest.raises(ConfigurationError, match="not a service account key") as ei:
            _gcs(bad)
        assert bad not in ei.value.message

    def test_adc_when_no_key(self, adc):
        provider = _gcs(None)
        assert (provider._client.project, provider._signs_locally) == ("adc-project", False)

    def test_no_key_and_no_adc(self, monkeypatch):
        monkeypatch.setattr(google.auth, "default", _raise(auth_exceptions.DefaultCredentialsError("none")))
        with pytest.raises(ConfigurationError, match="no Application Default Credentials"):
            _gcs(None)

    def test_two_instances_share_nothing(self, key_json, adc):
        first, second = _gcs(key_json), _gcs(None, bucket="other")
        assert first._client is not second._client
        assert (first.bucket_name, second.bucket_name) == (BUCKET, "other")
        assert first._credentials is not second._credentials


class TestOperations:
    async def test_upload(self, key_json):
        provider = _gcs(key_json, visibility="public")
        provider._bucket = MagicMock()
        url = await provider.upload(b"hi", "/a/b.txt", "text/plain")
        provider._bucket.blob.assert_called_once_with("a/b.txt")
        provider._bucket.blob.return_value.upload_from_string.assert_called_once_with(b"hi", content_type="text/plain")
        assert url == f"https://storage.googleapis.com/{BUCKET}/a/b.txt"

    async def test_upload_calls_generate_signed_url_when_private(self, key_json):
        provider = _gcs(key_json)  # private by default
        provider._bucket = MagicMock()
        await provider.upload(b"hi", "/a/b.txt", "text/plain")
        provider._bucket.blob.return_value.generate_signed_url.assert_called_once()

    async def test_public_url(self, key_json):
        provider = _gcs(key_json, public_url="https://cdn.example.com/", visibility="public")
        assert await provider.get_url("/a/b.txt") == "https://cdn.example.com/a/b.txt"

    async def test_delete_of_a_missing_object_succeeds(self, key_json):
        provider = _gcs(key_json)
        provider._bucket = MagicMock()
        provider._bucket.blob.return_value.delete.side_effect = api.NotFound("gone")
        assert await provider.delete("a/b.txt") is True

    async def test_delete_other_errors_propagate(self, key_json):
        provider = _gcs(key_json)
        provider._bucket = MagicMock()
        provider._bucket.blob.return_value.delete.side_effect = api.Forbidden("no")
        with pytest.raises(api.Forbidden):
            await provider.delete("a/b.txt")

    async def test_list(self, key_json, monkeypatch):
        provider = _gcs(key_json, visibility="public")
        when = datetime(2026, 9, 1, tzinfo=timezone.utc)
        blobs = [SimpleNamespace(name="a/1.jpg", size=1, updated=when),
                 SimpleNamespace(name="a/2.jpg", size=2, updated=when)]
        seen = {}

        def list_blobs(bucket, prefix=None):
            seen.update(bucket=bucket, prefix=prefix)
            return iter(blobs)
        monkeypatch.setattr(provider._client, "list_blobs", list_blobs)
        files = await provider.list_files("/a/")
        assert seen == {"bucket": BUCKET, "prefix": "a/"}
        assert [(f["path"], f["size"]) for f in files] == [("a/1.jpg", 1), ("a/2.jpg", 2)]
        assert files[0]["url"] == f"https://storage.googleapis.com/{BUCKET}/a/1.jpg"
        assert files[0]["last_modified"] == when.isoformat()


class TestSignedUrls:
    async def test_signed_with_the_key(self, key_json):
        url = await _gcs(key_json).get_url("a/b.txt", expires=60)
        assert url.startswith(f"https://storage.googleapis.com/{BUCKET}/a/b.txt?")
        assert "X-Goog-Signature=" in url

    async def test_adc_signs_through_iam(self, adc, monkeypatch):
        calls = []

        def sign(message, access_token, service_account_email, *args, **kwargs):
            calls.append((access_token, service_account_email))
            return "c2lnbmF0dXJl"
        monkeypatch.setattr(_signing, "_sign_message", sign)
        url = await _gcs(None, signing_service_account=SIGNER).get_url("a/b.txt", expires=60)
        assert calls == [("adc-token", SIGNER)]
        assert "X-Goog-Signature=" in url

    async def test_adc_without_a_signer_is_a_configuration_error(self, adc):
        with pytest.raises(ConfigurationError, match="signing_service_account"):
            await _gcs(None).get_url("a/b.txt", expires=60)


class TestCheck:
    async def test_ok_lists_one_object(self, key_json, monkeypatch):
        provider = _gcs(key_json)
        seen = {}

        def list_blobs(bucket, max_results=None, timeout=None):
            seen.update(bucket=bucket, max_results=max_results)
            return iter([])
        monkeypatch.setattr(provider._client, "list_blobs", list_blobs)
        result = await provider.check()
        assert seen == {"bucket": BUCKET, "max_results": 1}
        assert (result.status, result.detail) == (pc.OK, {"bucket": BUCKET, "signed_urls": True})

    async def test_write_uploads_and_deletes_one_object(self, key_json, monkeypatch):
        provider = _gcs(key_json)
        monkeypatch.setattr(provider._client, "list_blobs", lambda *a, **k: iter([]))
        provider._bucket = MagicMock()
        result = await provider.check(write=True)
        blob = provider._bucket.blob.return_value
        assert provider._bucket.blob.call_args.args[0].startswith(".kirak-check-")
        assert blob.upload_from_string.call_count == 1
        assert blob.delete.call_count == 1
        assert result.status == pc.OK
        assert "written" in result.message

    @pytest.mark.parametrize("exc,expected", [
        (auth_exceptions.RefreshError("invalid_grant"), pc.CREDENTIALS_INVALID),
        (api.Unauthorized("no"), pc.CREDENTIALS_INVALID),
        (api.Forbidden("no"), pc.PERMISSION_DENIED),
        (api.NotFound("no bucket"), pc.RESOURCE_NOT_FOUND),
        (api.DeadlineExceeded("slow"), pc.PROVIDER_TIMEOUT),
        (requests.Timeout(), pc.PROVIDER_TIMEOUT),
        (requests.ConnectionError("down"), pc.PROVIDER_UNREACHABLE),
    ])
    async def test_errors(self, key_json, monkeypatch, exc, expected):
        provider = _gcs(key_json)
        monkeypatch.setattr(provider._client, "list_blobs", _raise(exc))
        result = await provider.check()
        assert (result.status, result.code) == (pc.FAILED, expected)
        assert json.loads(key_json)["private_key"] not in repr(result)

    async def test_unknown_error_is_unverified(self, key_json, monkeypatch):
        provider = _gcs(key_json)
        monkeypatch.setattr(provider._client, "list_blobs", _raise(api.InternalServerError("boom")))
        result = await provider.check()
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)

    async def test_messages_name_the_service(self, key_json, monkeypatch):
        provider = _gcs(key_json)
        monkeypatch.setattr(provider._client, "list_blobs", _raise(api.Forbidden("no")))
        assert (await provider.check()).message.startswith("Google Cloud Storage refused access")

    async def test_adc_without_a_signer_passes_but_says_so(self, adc, monkeypatch):
        provider = _gcs(None)
        monkeypatch.setattr(provider._client, "list_blobs", lambda *a, **k: iter([]))
        result = await provider.check()
        assert (result.status, result.detail["signed_urls"]) == (pc.OK, False)
        assert "signing_service_account" in result.message

    async def test_adc_signer_without_permission_is_a_warning(self, adc, monkeypatch):
        provider = _gcs(None, signing_service_account=SIGNER)
        monkeypatch.setattr(provider._client, "list_blobs", lambda *a, **k: iter([]))
        monkeypatch.setattr(_signing, "_sign_message", _raise(auth_exceptions.TransportError("403")))
        result = await provider.check()
        assert (result.status, result.code, result.detail["signed_urls"]) == (pc.WARNING, pc.PERMISSION_DENIED, False)
        assert "iam.serviceAccounts.signBlob" in result.message

    async def test_adc_signer_that_works(self, adc, monkeypatch):
        provider = _gcs(None, signing_service_account=SIGNER)
        monkeypatch.setattr(provider._client, "list_blobs", lambda *a, **k: iter([]))
        monkeypatch.setattr(_signing, "_sign_message", lambda *a, **k: "c2lnbmF0dXJl")
        result = await provider.check()
        assert (result.status, result.detail["signed_urls"]) == (pc.OK, True)
