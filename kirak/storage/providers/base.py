# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Abstract base class for storage providers."""

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

import httpx

from kirak.core.exceptions import ConfigurationError, ValidationError
from kirak.core.http import KIND_UNEXPECTED
from kirak.core.provider_check import ProviderCheckMixin
from kirak.core.providers import TimedProviderMixin


class StorageProvider(TimedProviderMixin, ProviderCheckMixin, ABC):
    """
    Abstract base class for all storage providers.

    All providers receive a config dict and an optional reference to the
    Storage module instance, consistent with the payments provider pattern.

    Class attributes a provider declares:
        TYPE_NAME:     the "type" string used in kirak.json.
        SECRET_FIELDS: config fields read from env vars, never from kirak.json.
                       Field F on instance "main" is read from KIRAK_STORAGE_MAIN_F.
    """

    TYPE_NAME: str = ""
    SECRET_FIELDS: Tuple[str, ...] = ()
    READ_URL_SECONDS = 120     # lifetime of the URL read() fetches a file through
    READ_TIMEOUT_SECONDS = 30.0
    CHECK_LABEL: str = ""  # the service named in check() and error messages

    # An instance is private unless its config opts into public: see the visibility setting.
    DEFAULT_VISIBILITY = "private"
    DEFAULT_SIGNED_URL_TTL = 3600

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        self.config = config
        self.storage = storage

    @property
    def instance_name(self) -> str:
        """The kirak.json instance name; falls back to the type when built directly."""
        return self.config.get("name") or self.TYPE_NAME

    @property
    def visibility(self) -> str:
        """'public' or 'private' (the default). private instances return signed, expiring URLs."""
        return (self.config.get("visibility") or self.DEFAULT_VISIBILITY).strip().lower()

    @property
    def is_private(self) -> bool:
        return self.visibility != "public"

    def _signed_url_ttl(self) -> int:
        """Seconds a signed URL lives when get_url is called without expires."""
        ttl = getattr(getattr(self.storage, "config", None), "signed_url_ttl", None)
        return int(ttl) if ttl else self.DEFAULT_SIGNED_URL_TTL

    def _require(self, *fields: str) -> None:
        """Fail early when a required config field is missing."""
        missing = [f for f in fields if not self.config.get(f)]
        if missing:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' is missing: {', '.join(missing)}",
                config_key=f"storage.providers.{self.instance_name}",
            )

    def after_mount(self, app: Any) -> None:
        """Called once after the storage router is mounted. Override to add routes or mounts."""

    async def close(self) -> None:
        """Called on app shutdown for every instance that was created. Override to close
        clients that hold connections (sessions, pools)."""

    def error_code(self, exc: Exception) -> Optional[str]:
        """The backend's own code for a failed call (e.g. "InvalidAccessKeyId"), or None.
        Never its message: a backend may echo part of a key in it."""
        return None

    def error_kind(self, exc: Exception) -> str:
        """The error kind (kirak.core.http) of a failed backend call: unavailable when the backend is
        down, unreachable or refuses Kirak's credentials or settings, rejected when it refused the
        request itself, unexpected (the default) for anything else."""
        return KIND_UNEXPECTED

    async def read(self, path: str, max_bytes: int) -> Optional[bytes]:
        """The bytes of the file at path, or None when there is none. A file larger than
        max_bytes is refused (ValidationError) without reading the rest.

        Fetched through a short-lived URL of the file (get_url), so a provider needs no read
        call of its own; override it when the provider can read directly.
        """
        url = await self.get_url(path, expires=self.READ_URL_SECONDS)
        chunks: List[bytes] = []
        size = 0
        async with httpx.AsyncClient(timeout=self.READ_TIMEOUT_SECONDS) as client:
            async with client.stream("GET", url) as response:
                if response.status_code == 404:
                    return None
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise file_too_large(path, max_bytes)
                    chunks.append(chunk)
        return b"".join(chunks)

    @abstractmethod
    async def upload(self, file_bytes: bytes, path: str, content_type: str = "application/octet-stream") -> str:
        """
        Upload file bytes to storage.

        Args:
            file_bytes: Raw file content
            path: Logical path / object key (e.g. "images/articles/abc.jpg")
            content_type: MIME type of the file

        Returns:
            Public URL of the uploaded file
        """

    @abstractmethod
    async def delete(self, path: str) -> bool:
        """
        Delete a file from storage.

        Args:
            path: Logical path / object key

        Returns:
            True once the file is gone, also when it did not exist (every provider: a delete is idempotent)
        """

    @abstractmethod
    async def get_url(self, path: str, expires: Optional[int] = None) -> str:
        """
        Get the URL for a stored file.

        A custom provider should honour self.visibility: a private instance must return a
        signed URL that expires (use expires, or self._signed_url_ttl() when it is None); a
        public instance returns a permanent URL. An explicit expires always means "a URL
        that expires", even on a public instance.

        Args:
            path: Logical path / object key
            expires: Expiry in seconds. None means self._signed_url_ttl() for a private
                     instance, or a permanent URL for a public one.

        Returns:
            URL string
        """

    @abstractmethod
    async def list_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        """
        List files at a given path prefix.

        Args:
            prefix: Path prefix to list under (e.g. "images/articles/")

        Returns:
            List of {"path": str, "size": int, "url": str, "last_modified": ISO 8601 str or None}
            plus any provider extras
        """


def file_too_large(path: str, max_bytes: int) -> ValidationError:
    return ValidationError(f"File '{path}' is larger than {max_bytes} bytes", field="path")
