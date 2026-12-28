# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Azure Blob Storage provider."""

import base64
import binascii
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError, ServiceRequestError, ServiceResponseError
from azure.storage.blob import BlobSasPermissions, ContentSettings, generate_blob_sas
from azure.storage.blob.aio import BlobServiceClient

from kirak.catalog.specs import storage as _specs
from kirak.core.exceptions import ConfigurationError, ValidationError
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED, kind_for_status
from kirak.core.provider_check import CREDENTIALS_MALFORMED, OFFLINE, PERMISSION_DENIED, CheckResult, azure_call

from ..providers.base import StorageProvider
from .s3 import CHECK_OBJECT_PREFIX

AZURE_ACCOUNT_URL = "https://{account}.blob.core.windows.net"
# A user delegation key (Entra ID signing) lives at most 7 days; a SAS it signs cannot
# outlive it. Keys are requested for at least a day and reused until they run out.
DELEGATION_KEY_MAX = timedelta(days=7)
DELEGATION_KEY_MIN = timedelta(days=1)
CLOCK_SKEW = timedelta(minutes=5)


class AzureBlobProvider(StorageProvider):
    """
    Azure Blob Storage provider (async SDK).

    Credentials, first match wins: the connection_string secret; account_name with the
    account_key secret; account_name alone, using the app's Azure identity
    (DefaultAzureCredential: managed identity, workload identity, `az login`).
    get_url with expires returns a SAS URL, signed with the account key, or with a user
    delegation key under an Azure identity (needs the Storage Blob Delegator role).

    Requires: pip install kirak[storage-azure]
    """

    TYPE_NAME = "azure"
    SECRET_FIELDS = _specs.AZURE.secret_fields
    CHECK_LABEL = "Azure Blob Storage"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        super().__init__(config, storage)
        self._require("container")
        if not config.get("connection_string"):
            self._require("account_name")  # or connection_string: the message names the simpler one
        self.container_name = config["container"]
        self._service, self._identity = self._new_client()
        self._container = self._service.get_container_client(self.container_name)
        self.account_name = self._service.account_name
        self._account_key = getattr(self._service.credential, "account_key", None)
        self._delegation_key = None
        self._delegation_key_expiry: Optional[datetime] = None

    def _new_client(self) -> Tuple[BlobServiceClient, Any]:
        """A service client and the identity credential it uses (None with a key or a
        connection string). Both hold an aiohttp session once used; close both."""
        connection_string = self.config.get("connection_string")
        if connection_string:
            try:
                return BlobServiceClient.from_connection_string(connection_string), None
            except ValueError:
                raise ConfigurationError(
                    f"Storage provider '{self.instance_name}': connection_string is malformed",
                    config_key=f"storage.providers.{self.instance_name}",
                ) from None  # the SDK's message can quote the string, key included
        account_url = self.config.get("account_url") or AZURE_ACCOUNT_URL.format(account=self.config["account_name"])
        account_key = self.config.get("account_key")
        if account_key:
            return BlobServiceClient(account_url, credential={"account_name": self.config["account_name"],
                                                              "account_key": account_key}), None
        from azure.identity.aio import DefaultAzureCredential
        identity = DefaultAzureCredential()
        return BlobServiceClient(account_url, credential=identity), identity

    async def close(self) -> None:
        await self._service.close()
        if self._identity is not None:
            await self._identity.close()

    def error_code(self, exc: Exception) -> Optional[str]:
        code = getattr(exc, "error_code", None) if isinstance(exc, HttpResponseError) else None
        # The SDK gives a StorageErrorCode enum for known codes; its value is Azure's own code.
        return str(getattr(code, "value", code)) if code else None

    def error_kind(self, exc: Exception) -> str:
        from azure.identity import CredentialUnavailableError

        if isinstance(exc, HttpResponseError) and exc.status_code:
            return kind_for_status(exc.status_code)
        # Azure could not be reached, or no identity could be found.
        if isinstance(exc, (ServiceRequestError, ServiceResponseError, CredentialUnavailableError)):
            return KIND_UNAVAILABLE
        return KIND_UNEXPECTED

    def _public_url(self, path: str) -> str:
        key = path.lstrip("/")
        public_url = self.config.get("public_url")
        if public_url:
            return f"{public_url.rstrip('/')}/{key}"
        return self._endpoint_url(key)

    def _endpoint_url(self, key: str) -> str:
        # A SAS connection string puts its token in the client's URLs: never return it.
        return self._container.get_blob_client(key).url.split("?", 1)[0]

    async def _url_for(self, path: str, expires: Optional[int] = None) -> str:
        """A SAS URL that expires for a private instance (or whenever expires is given), the
        permanent public URL for a public one."""
        if self.is_private or expires:
            return await self._signed_url(path, expires or self._signed_url_ttl())
        return self._public_url(path)

    async def _signed_url(self, path: str, expires: int) -> str:
        key = path.lstrip("/")
        expiry = datetime.now(timezone.utc) + timedelta(seconds=expires)
        signer: Dict[str, Any] = {"account_key": self._account_key}
        if not self._account_key:
            signer = {"user_delegation_key": await self._user_delegation_key(expiry)}
        sas = generate_blob_sas(self.account_name, self.container_name, key,
                                permission=BlobSasPermissions(read=True), expiry=expiry, **signer)
        # To the storage endpoint, never public_url: a CDN would cache the signed response.
        return f"{self._endpoint_url(key)}?{sas}"

    async def upload(
        self,
        file_bytes: bytes,
        path: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        # Without content_settings every blob would be served as application/octet-stream.
        await self._container.upload_blob(path.lstrip("/"), file_bytes, overwrite=True,
                                          content_settings=ContentSettings(content_type=content_type))
        return await self._url_for(path)

    async def delete(self, path: str) -> bool:
        try:
            await self._container.delete_blob(path.lstrip("/"))
        except ResourceNotFoundError:
            pass  # already gone: S3 treats it the same, and thumbnail deletes rely on it
        return True

    async def get_url(self, path: str, expires: Optional[int] = None) -> str:
        return await self._url_for(path, expires)

    async def _user_delegation_key(self, expiry: datetime):
        if self._identity is None:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' cannot sign URLs: its connection string has no "
                f"AccountKey. Use a key, or an Azure identity with the Storage Blob Delegator role",
                config_key=f"storage.providers.{self.instance_name}",
            )
        now = datetime.now(timezone.utc)
        if expiry > now + DELEGATION_KEY_MAX:
            raise ValidationError(f"expires can be at most {DELEGATION_KEY_MAX.days} days with an Azure identity")
        if self._delegation_key is None or self._delegation_key_expiry < expiry:
            key_expiry = min(max(expiry, now + DELEGATION_KEY_MIN), now + DELEGATION_KEY_MAX)
            self._delegation_key = await self._service.get_user_delegation_key(now - CLOCK_SKEW, key_expiry)
            self._delegation_key_expiry = key_expiry
        return self._delegation_key

    async def list_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        # The async iterator follows every result page.
        results: List[Dict[str, Any]] = []
        async for blob in self._container.list_blobs(name_starts_with=prefix.lstrip("/")):
            results.append({
                "path": blob.name,
                "size": blob.size,
                "url": await self._url_for(blob.name),
                "last_modified": blob.last_modified.isoformat() if blob.last_modified else None,
            })
        return results

    def _check_offline(self) -> Optional[CheckResult]:
        account_key = self.config.get("account_key")
        if not account_key:
            return None
        try:
            base64.b64decode(account_key, validate=True)
        except (binascii.Error, ValueError):
            return CheckResult.failed(CREDENTIALS_MALFORMED, "account_key is not base64, as Azure account keys are",
                                      layer=OFFLINE)
        return None

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists at most one blob, which needs valid credentials, the container and list
        permission; with write=True, also uploads and deletes one blob. Under an Azure
        identity, also gets a user delegation key, which signed URLs need. Uses a client of
        its own, closed at the end: the aio clients cannot be reused once closed."""
        service, identity = self._new_client()
        try:
            return await self._check_with(service.get_container_client(self.container_name), service, write)
        finally:
            await service.close()
            if identity is not None:
                await identity.close()

    async def _check_with(self, container, service: BlobServiceClient, write: bool) -> CheckResult:
        what = f"container '{self.container_name}'"
        key = f"{CHECK_OBJECT_PREFIX}{uuid.uuid4().hex}"

        async def list_one():
            async for _ in container.list_blobs(results_per_page=1):
                break
        calls = [list_one]
        if write:
            calls += [lambda: container.upload_blob(key, b"kirak check", overwrite=True),
                      lambda: container.delete_blob(key)]
        for call in calls:
            _, failure = await azure_call(call, self.CHECK_LABEL, what)
            if failure:
                return failure
        action = "listed and written to" if write else "listed"
        message = f"The {what} can be {action}"
        if self._account_key:
            return CheckResult.ok(message, container=self.container_name, signed_urls=True)
        if self._identity is None:
            return CheckResult.ok(f"{message}; get_url with expires needs an AccountKey in the connection string",
                                  container=self.container_name, signed_urls=False)
        now = datetime.now(timezone.utc)
        _, failure = await azure_call(lambda: service.get_user_delegation_key(now - CLOCK_SKEW, now + timedelta(hours=1)),
                                      self.CHECK_LABEL, "user delegation keys")
        if failure:
            return CheckResult.warning(PERMISSION_DENIED, (
                f"{message}, but URLs cannot be signed: the app's identity needs the Storage Blob Delegator "
                f"role ({failure.message})"), container=self.container_name, signed_urls=False)
        return CheckResult.ok(message, container=self.container_name, signed_urls=True)
