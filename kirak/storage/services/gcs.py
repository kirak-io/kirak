# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Google Cloud Storage provider."""

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional

import google.auth
from google.api_core.exceptions import GoogleAPICallError, NotFound
from google.auth import exceptions as auth_exceptions
from google.auth.transport.requests import Request
from google.cloud import storage as gcs
from google.oauth2 import service_account

from kirak.catalog.specs import storage as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED, kind_for_status
from kirak.core.provider_check import PERMISSION_DENIED, CheckResult, gcs_call

from ..providers.base import StorageProvider
from .s3 import CHECK_OBJECT_PREFIX

GCS_PUBLIC_URL = "https://storage.googleapis.com/{bucket}"
# cloud-platform: the IAM signBlob call made for signed URLs under ADC needs it.
GCS_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)


class GcsProvider(StorageProvider):
    """
    Google Cloud Storage provider.

    Credentials: the credentials_json secret (a service account key, as JSON) or, when it
    is unset, Application Default Credentials (Cloud Run, GKE, `gcloud auth
    application-default login`). Signed URLs (get_url with expires) are signed with the
    key's private key; under ADC they are signed by signing_service_account through the
    IAM signBlob API.

    Requires: pip install kirak[storage-gcs]
    """

    TYPE_NAME = "gcs"
    SECRET_FIELDS = _specs.GCS.secret_fields
    CHECK_LABEL = "Google Cloud Storage"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        super().__init__(config, storage)
        self._require("bucket")
        self.bucket_name = config["bucket"]
        self.signing_account = config.get("signing_service_account")
        self._credentials, project = self._load_credentials(config.get("credentials_json"))
        self._client = gcs.Client(project=config.get("project_id") or project, credentials=self._credentials)
        self._bucket = self._client.bucket(self.bucket_name)

    def _load_credentials(self, credentials_json: Optional[str]):
        """(credentials, their project id). Refuses a malformed key or a machine without ADC
        here, so a bad config fails at startup rather than on the first upload."""
        where = f"storage.providers.{self.instance_name}"
        if credentials_json:
            try:
                info = json.loads(credentials_json)
                credentials = service_account.Credentials.from_service_account_info(info, scopes=GCS_SCOPES)
            except (ValueError, TypeError, AttributeError) as exc:
                raise ConfigurationError(
                    f"Storage provider '{self.instance_name}': credentials_json is not a service account key "
                    f"({type(exc).__name__})",
                    config_key=where,
                ) from None  # the message of a key parse error can quote the key
            return credentials, info.get("project_id")
        try:
            return google.auth.default(scopes=GCS_SCOPES)
        except auth_exceptions.DefaultCredentialsError:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' has no credentials_json, and no Application Default "
                f"Credentials were found",
                config_key=where,
            ) from None

    def error_code(self, exc: Exception) -> Optional[str]:
        if isinstance(exc, GoogleAPICallError) and exc.code is not None:
            return str(exc.code)
        return None

    def error_kind(self, exc: Exception) -> str:
        import requests

        if isinstance(exc, GoogleAPICallError) and exc.code is not None:
            return kind_for_status(int(exc.code))
        # The credentials could not get a token, or GCS could not be reached.
        if isinstance(exc, (auth_exceptions.GoogleAuthError, requests.RequestException)):
            return KIND_UNAVAILABLE
        return KIND_UNEXPECTED

    @property
    def _signs_locally(self) -> bool:
        return isinstance(self._credentials, service_account.Credentials)

    def _public_url(self, path: str) -> str:
        base = self.config.get("public_url") or GCS_PUBLIC_URL.format(bucket=self.bucket_name)
        return f"{base.rstrip('/')}/{path.lstrip('/')}"

    def _url_for(self, path: str, expires: Optional[int] = None) -> str:
        """A V4 signed URL that expires for a private instance (or whenever expires is given),
        the permanent public URL for a public one. Blocking: call off the event loop."""
        if self.is_private or expires:
            return self._signed_url(path.lstrip("/"), expires or self._signed_url_ttl())
        return self._public_url(path)

    async def upload(
        self,
        file_bytes: bytes,
        path: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        blob = self._bucket.blob(path.lstrip("/"))
        await asyncio.to_thread(blob.upload_from_string, file_bytes, content_type=content_type)
        if self.is_private:
            return await asyncio.to_thread(self._url_for, path)
        return self._public_url(path)

    async def delete(self, path: str) -> bool:
        await asyncio.to_thread(self._delete, path.lstrip("/"))
        return True

    def _delete(self, key: str) -> None:
        try:
            self._bucket.blob(key).delete()
        except NotFound:
            pass  # already gone: S3 treats it the same, and thumbnail deletes rely on it

    async def get_url(self, path: str, expires: Optional[int] = None) -> str:
        if self.is_private or expires:
            return await asyncio.to_thread(self._url_for, path, expires)
        return self._public_url(path)

    def _signed_url(self, key: str, expires: int) -> str:
        signer: Dict[str, Any] = {}
        if not self._signs_locally:
            if not self.signing_account:
                raise ConfigurationError(
                    f"Storage provider '{self.instance_name}' cannot sign URLs: set credentials_json, or "
                    f"signing_service_account for Application Default Credentials",
                    config_key=f"storage.providers.{self.instance_name}.signing_service_account",
                )
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            signer = {"service_account_email": self.signing_account, "access_token": self._credentials.token}
        return self._bucket.blob(key).generate_signed_url(
            version="v4", expiration=timedelta(seconds=expires), method="GET", **signer,
        )

    async def list_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self._list_all, prefix.lstrip("/"))

    def _list_all(self, prefix: str) -> List[Dict[str, Any]]:
        # The iterator follows every result page.
        return [
            {
                "path": blob.name,
                "size": blob.size,
                "url": self._url_for(blob.name),
                "last_modified": blob.updated.isoformat() if blob.updated else None,
            }
            for blob in self._client.list_blobs(self.bucket_name, prefix=prefix)
        ]

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists at most one object, which needs valid credentials, the bucket and list
        permission; with write=True, also uploads and deletes one object. Under ADC with
        signing_service_account, also signs one URL, which proves signed URLs will work."""
        bucket = f"bucket '{self.bucket_name}'"
        blob = self._bucket.blob(f"{CHECK_OBJECT_PREFIX}{uuid.uuid4().hex}")
        calls = [lambda: list(self._client.list_blobs(self.bucket_name, max_results=1, timeout=timeout))]
        if write:
            calls += [lambda: blob.upload_from_string(b"kirak check", timeout=timeout),
                      lambda: blob.delete(timeout=timeout)]
        for call in calls:
            _, failure = await gcs_call(call, self.CHECK_LABEL, bucket)
            if failure:
                return failure
        action = "listed and written to" if write else "listed"
        message = f"The {bucket} can be {action}"
        if self._signs_locally:
            return CheckResult.ok(message, bucket=self.bucket_name, signed_urls=True)
        if not self.signing_account:
            return CheckResult.ok(f"{message}; get_url with expires needs signing_service_account",
                                  bucket=self.bucket_name, signed_urls=False)
        try:
            await asyncio.to_thread(self._signed_url, blob.name, 60)
        except (auth_exceptions.TransportError, auth_exceptions.RefreshError):
            return CheckResult.warning(PERMISSION_DENIED, (
                f"{message}, but URLs cannot be signed as '{self.signing_account}': the app's identity needs "
                f"iam.serviceAccounts.signBlob on it"), bucket=self.bucket_name, signed_urls=False)
        return CheckResult.ok(message, bucket=self.bucket_name, signed_urls=True)
