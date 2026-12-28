# SPDX-License-Identifier: Apache-2.0
"""AzureBlobProvider. Network calls go to fakes; building clients and signing SAS tokens
is real (both are local)."""
import base64
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("azure.storage.blob")

import azure.identity.aio  # noqa: E402
from azure.core import exceptions as az  # noqa: E402
from azure.identity import CredentialUnavailableError  # noqa: E402
from azure.storage.blob import UserDelegationKey  # noqa: E402

from kirak.core import provider_check as pc  # noqa: E402
from kirak.core.exceptions import ConfigurationError, ValidationError  # noqa: E402
from kirak.core.providers import assert_provider_conforms  # noqa: E402
from kirak.storage.providers.base import StorageProvider  # noqa: E402
from kirak.storage.services.azure import AzureBlobProvider  # noqa: E402

ACCOUNT = "acct"
CONTAINER = "assets"
KEY = base64.b64encode(b"k" * 64).decode()
CONNECTION = (f"DefaultEndpointsProtocol=https;AccountName={ACCOUNT};AccountKey={KEY};"
              f"EndpointSuffix=core.windows.net")
SAS_CONNECTION = f"BlobEndpoint=https://{ACCOUNT}.blob.core.windows.net/;SharedAccessSignature=sv=2024&sig=abc"
BASE_URL = f"https://{ACCOUNT}.blob.core.windows.net/{CONTAINER}"


class _Identity:
    """Stands in for DefaultAzureCredential (no network, records close())."""
    instances = []

    def __init__(self, **kwargs):
        self.closed = False
        _Identity.instances.append(self)

    async def get_token(self, *scopes, **kwargs):
        return SimpleNamespace(token="t", expires_on=2 ** 31)

    async def close(self):
        self.closed = True


@pytest.fixture
def identity(monkeypatch):
    _Identity.instances = []
    monkeypatch.setattr(azure.identity.aio, "DefaultAzureCredential", _Identity)


def _azure(**config):
    base = {"name": "main", "container": CONTAINER, "account_name": ACCOUNT, "account_key": KEY}
    return AzureBlobProvider({**base, **config})


class _Blobs:
    """An async iterator over fake blobs, as list_blobs returns."""

    def __init__(self, blobs=()):
        self._blobs = list(blobs)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._blobs:
            raise StopAsyncIteration
        return self._blobs.pop(0)


def _fake_container(blobs=(), list_error=None):
    container = MagicMock()
    container.upload_blob = AsyncMock()
    container.delete_blob = AsyncMock()
    if list_error is not None:
        container.list_blobs = MagicMock(side_effect=list_error)
    else:
        container.list_blobs = MagicMock(side_effect=lambda **kwargs: _Blobs(blobs))
    return container


def _stub(provider, blobs=()):
    """Replaces the network calls of the provider's real container client (its URLs stay real)."""
    fake = _fake_container(blobs)
    for name in ("upload_blob", "delete_blob", "list_blobs"):
        setattr(provider._container, name, getattr(fake, name))
    return provider._container


def _fake_client(provider, container, delegation=None, identity=None):
    """Makes the provider's check use a fake service client; returns that client."""
    service = MagicMock()
    service.get_container_client.return_value = container
    service.close = AsyncMock()
    service.get_user_delegation_key = delegation or AsyncMock(return_value=_delegation_key())
    provider._new_client = lambda: (service, identity)
    return service


def _delegation_key():
    key = UserDelegationKey()
    key.signed_oid, key.signed_tid = "oid", "tid"
    key.signed_start, key.signed_expiry = "2026-09-28T00:00:00Z", "2026-09-29T00:00:00Z"
    key.signed_service, key.signed_version = "b", "2024-08-04"
    key.value = KEY
    return key


def _error(cls, error_code=None, status_code=None, **kwargs):
    exc = cls(message="refused", **kwargs)
    exc.error_code, exc.status_code = error_code, status_code
    return exc


def test_conforms():
    assert_provider_conforms(AzureBlobProvider, StorageProvider)


class TestCredentials:
    def test_account_key(self):
        provider = _azure()
        assert (provider.account_name, provider._account_key, provider._identity) == (ACCOUNT, KEY, None)

    def test_connection_string(self):
        provider = _azure(account_name=None, account_key=None, connection_string=CONNECTION)
        assert (provider.account_name, provider._account_key) == (ACCOUNT, KEY)

    def test_malformed_connection_string_is_not_quoted(self):
        with pytest.raises(ConfigurationError, match="connection_string is malformed") as ei:
            _azure(account_name=None, connection_string="AccountKey=secretvalue")
        assert "secretvalue" not in ei.value.message

    def test_identity_when_no_key(self, identity):
        provider = _azure(account_key=None)
        assert provider._identity is _Identity.instances[0]
        assert provider._account_key is None

    def test_container_is_required(self):
        with pytest.raises(ConfigurationError, match="container"):
            _azure(container=None)

    def test_account_name_is_required_without_connection_string(self):
        with pytest.raises(ConfigurationError, match="account_name"):
            _azure(account_name=None)

    def test_account_url_overrides(self):
        provider = _azure(account_url="https://acct.blob.core.chinacloudapi.cn")
        assert provider._public_url("a.txt") == f"https://acct.blob.core.chinacloudapi.cn/{CONTAINER}/a.txt"

    def test_two_instances_share_nothing(self):
        first, second = _azure(), _azure(container="other", account_name="acct2")
        assert first._service is not second._service
        assert (first.container_name, second.account_name) == (CONTAINER, "acct2")


class TestOperations:
    async def test_upload_sets_the_content_type(self):
        provider = _azure(visibility="public")
        _stub(provider)
        url = await provider.upload(b"hi", "/a/b.txt", "text/plain")
        args, kwargs = provider._container.upload_blob.call_args
        assert args == ("a/b.txt", b"hi")
        assert (kwargs["overwrite"], kwargs["content_settings"].content_type) == (True, "text/plain")
        assert url == f"{BASE_URL}/a/b.txt"

    async def test_upload_returns_a_sas_url_when_private(self):
        provider = _azure()  # private by default
        _stub(provider)
        url = await provider.upload(b"hi", "/a/b.txt", "text/plain")
        assert "sig=" in url

    async def test_public_url(self):
        assert await _azure(public_url="https://cdn.example.com/", visibility="public").get_url("/a.txt") == "https://cdn.example.com/a.txt"

    def test_a_sas_connection_string_never_leaks_its_token(self):
        provider = _azure(account_name=None, account_key=None, connection_string=SAS_CONNECTION)
        assert provider._public_url("a.txt") == f"{BASE_URL}/a.txt"

    async def test_delete_of_a_missing_blob_succeeds(self):
        provider = _azure()
        _stub(provider).delete_blob.side_effect = _error(az.ResourceNotFoundError, "BlobNotFound", 404)
        assert await provider.delete("a.txt") is True

    async def test_delete_other_errors_propagate(self):
        provider = _azure()
        _stub(provider).delete_blob.side_effect = _error(az.HttpResponseError, "AuthorizationFailure", 403)
        with pytest.raises(az.HttpResponseError):
            await provider.delete("a.txt")

    async def test_list(self):
        provider = _azure(visibility="public")
        when = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _stub(provider, [SimpleNamespace(name="a/1.jpg", size=1, last_modified=when),
                         SimpleNamespace(name="a/2.jpg", size=2, last_modified=when)])
        files = await provider.list_files("/a/")
        assert provider._container.list_blobs.call_args.kwargs == {"name_starts_with": "a/"}
        assert [(f["path"], f["size"], f["url"]) for f in files] == [
            ("a/1.jpg", 1, f"{BASE_URL}/a/1.jpg"), ("a/2.jpg", 2, f"{BASE_URL}/a/2.jpg")]
        assert files[0]["last_modified"] == when.isoformat()

    async def test_close(self, identity):
        provider = _azure(account_key=None)
        provider._service = MagicMock(close=AsyncMock())
        await provider.close()
        provider._service.close.assert_awaited_once()
        assert provider._identity.closed


class TestSignedUrls:
    async def test_signed_with_the_account_key(self):
        url = await _azure(public_url="https://cdn.example.com").get_url("a/b.txt", expires=60)
        assert url.startswith(f"{BASE_URL}/a/b.txt?")
        assert "sig=" in url and "sp=r" in url

    async def test_identity_uses_one_cached_delegation_key(self, identity):
        provider = _azure(account_key=None)
        provider._service.get_user_delegation_key = AsyncMock(return_value=_delegation_key())
        first = await provider.get_url("a.txt", expires=60)
        await provider.get_url("b.txt", expires=120)
        assert provider._service.get_user_delegation_key.await_count == 1
        assert "skoid=oid" in first and "sig=" in first

    async def test_identity_limit_is_seven_days(self, identity):
        with pytest.raises(ValidationError, match="7 days"):
            await _azure(account_key=None).get_url("a.txt", expires=8 * 24 * 3600)

    async def test_sas_connection_string_cannot_sign(self):
        provider = _azure(account_name=None, account_key=None, connection_string=SAS_CONNECTION)
        with pytest.raises(ConfigurationError, match="no AccountKey"):
            await provider.get_url("a.txt", expires=60)


class TestCheck:
    async def test_ok_lists_one_blob_and_closes_its_client(self):
        provider = _azure()
        container = _fake_container([SimpleNamespace(name="x")])
        service = _fake_client(provider, container)
        result = await provider.check()
        assert container.list_blobs.call_args.kwargs == {"results_per_page": 1}
        assert (result.status, result.detail) == (pc.OK, {"container": CONTAINER, "signed_urls": True})
        service.close.assert_awaited_once()

    async def test_write_uploads_and_deletes_one_blob(self):
        provider = _azure()
        container = _fake_container()
        _fake_client(provider, container)
        result = await provider.check(write=True)
        assert container.upload_blob.call_args.args[0].startswith(".kirak-check-")
        assert container.delete_blob.call_args.args[0] == container.upload_blob.call_args.args[0]
        assert (result.status, "written" in result.message) == (pc.OK, True)

    @pytest.mark.parametrize("exc,expected", [
        (_error(az.ClientAuthenticationError, "AuthenticationFailed", 403), pc.CREDENTIALS_INVALID),
        (CredentialUnavailableError("no identity"), pc.CREDENTIALS_MISSING),
        (_error(az.ResourceNotFoundError, "ContainerNotFound", 404), pc.RESOURCE_NOT_FOUND),
        (_error(az.HttpResponseError, "AuthorizationPermissionMismatch", 403), pc.PERMISSION_DENIED),
        (az.ServiceRequestTimeoutError("slow"), pc.PROVIDER_TIMEOUT),
        (az.ServiceRequestError("down"), pc.PROVIDER_UNREACHABLE),
    ])
    async def test_errors(self, exc, expected):
        provider = _azure()
        service = _fake_client(provider, _fake_container(list_error=exc))
        result = await provider.check()
        assert (result.status, result.code) == (pc.FAILED, expected)
        assert KEY not in repr(result)
        service.close.assert_awaited_once()

    async def test_unknown_error_is_unverified(self):
        provider = _azure()
        _fake_client(provider, _fake_container(list_error=_error(az.HttpResponseError, "ServerBusy", 503)))
        result = await provider.check()
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)

    async def test_messages_name_the_service(self):
        provider = _azure()
        _fake_client(provider, _fake_container(list_error=_error(az.ClientAuthenticationError, "AuthenticationFailed")))
        assert (await provider.check()).message == "Azure Blob Storage rejected the credentials (AuthenticationFailed)"

    async def test_malformed_account_key_fails_offline(self):
        result = await _azure(account_key="not base64!").check()
        assert (result.status, result.code, result.layer) == (pc.FAILED, pc.CREDENTIALS_MALFORMED, pc.OFFLINE)

    async def test_identity_proves_it_can_sign(self, identity):
        provider = _azure(account_key=None)
        check_identity = _Identity()
        service = _fake_client(provider, _fake_container(), identity=check_identity)
        result = await provider.check()
        service.get_user_delegation_key.assert_awaited_once()
        assert (result.status, result.detail["signed_urls"]) == (pc.OK, True)
        assert check_identity.closed

    async def test_identity_without_delegator_role_is_a_warning(self, identity):
        provider = _azure(account_key=None)
        refused = AsyncMock(side_effect=_error(az.HttpResponseError, "AuthorizationPermissionMismatch", 403))
        _fake_client(provider, _fake_container(), delegation=refused, identity=_Identity())
        result = await provider.check()
        assert (result.status, result.code, result.detail["signed_urls"]) == (pc.WARNING, pc.PERMISSION_DENIED, False)
        assert "Storage Blob Delegator" in result.message

    async def test_sas_connection_string_passes_but_says_it_cannot_sign(self):
        provider = _azure(account_name=None, account_key=None, connection_string=SAS_CONNECTION)
        _fake_client(provider, _fake_container())
        result = await provider.check()
        assert (result.status, result.detail["signed_urls"]) == (pc.OK, False)


class TestStorageClose:
    async def test_closes_every_created_instance_even_after_a_failure(self, monkeypatch):
        from tests.test_storage.test_provider_selection import _storage
        monkeypatch.setenv("KIRAK_STORAGE_ONE_ACCOUNT_KEY", KEY)
        monkeypatch.setenv("KIRAK_STORAGE_TWO_ACCOUNT_KEY", KEY)
        storage = _storage({"one": {"type": "azure", "container": "c", "account_name": ACCOUNT},
                            "two": {"type": "azure", "container": "c", "account_name": ACCOUNT},
                            "unused": {"type": "azure", "container": "c", "account_name": ACCOUNT}},
                           default="one")
        first, second = storage._get_provider("one"), storage._get_provider("two")
        first.close = AsyncMock(side_effect=RuntimeError("boom"))
        second.close = AsyncMock()
        await storage.close()
        first.close.assert_awaited_once()
        second.close.assert_awaited_once()
