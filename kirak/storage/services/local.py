# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Local disk storage provider."""

import logging
import mimetypes
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from fastapi.staticfiles import StaticFiles

from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import PERMISSION_DENIED, RESOURCE_NOT_FOUND, CheckResult

from .. import signing
from ..providers.base import StorageProvider, file_too_large

# File written and deleted by check(write=True).
CHECK_FILE_PREFIX = ".kirak-check-"

# Uploads come from end users, so a served file must not run script on the API origin.
# Only these types are shown inline; the rest download.
INLINE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"})


def serving_headers(file_name: str) -> Dict[str, str]:
    media_type = mimetypes.guess_type(file_name)[0]
    headers = {"Content-Security-Policy": "sandbox"}
    if media_type not in INLINE_MEDIA_TYPES:
        headers["Content-Disposition"] = "attachment"
    return headers


class _SandboxedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Any):
        response = await super().get_response(path, scope)
        response.headers.update(serving_headers(path))
        return response


class LocalProvider(StorageProvider):
    """
    Stores files on the local filesystem under upload_dir.

    Serving depends on visibility (set up by after_mount() when the storage router is
    mounted):
      - public:  a FastAPI StaticFiles mount at /media/<instance name>. Permanent,
                 unauthenticated URLs.
      - private (default): a route at /media/<instance name> that serves a file only when
                 the request carries a valid, unexpired signature. get_url mints that URL;
                 a file cannot be read by guessing its path. Needs a signing key
                 (KIRAK_STORAGE_URL_SIGNING_KEY, or the JWT secret).

    Config keys: upload_dir (default "assets/media"), visibility. Two local instances must
    use different upload_dir values.

    No extra dependencies required -- uses only Python builtins.
    """

    TYPE_NAME = "local"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        super().__init__(config, storage)
        self.upload_dir = Path(config.get("upload_dir") or "assets/media")

    @property
    def url_prefix(self) -> str:
        return f"/media/{self.instance_name}"

    def after_mount(self, app: Any) -> None:
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        if self.is_private:
            self._mount_signed_route(app)
            return
        app.mount(
            self.url_prefix,
            _SandboxedStaticFiles(directory=str(self.upload_dir)),
            name=f"storage_media_{self.instance_name}",
        )
        logging.getLogger("kirak.storage").info(
            "Storage static files mounted at %s -> %s (public)", self.url_prefix, self.upload_dir
        )

    def _mount_signed_route(self, app: Any) -> None:
        """Serve a private instance's files only to requests carrying a valid signature."""
        from fastapi import Query
        from fastapi.responses import FileResponse

        if not signing.has_signing_key():
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' is private but no URL signing key is set. "
                f"Set {signing.SIGNING_KEY_ENV} (or {signing.FALLBACK_KEY_ENV}), or set "
                f"\"visibility\": \"public\" to serve its files without a signature.",
                config_key=f"storage.providers.{self.instance_name}.visibility",
            )
        instance = self.instance_name

        async def serve_media(file_path: str, exp: int = Query(0), sig: str = Query("")):
            if not signing.verify(instance, file_path, exp, sig):
                raise HTTPException(status_code=403, detail="Invalid or expired URL")
            full = self._full_path(file_path)
            if not full.is_file():
                raise HTTPException(status_code=404, detail="File not found")
            return FileResponse(str(full), headers=serving_headers(file_path))

        app.add_api_route(
            f"{self.url_prefix}/{{file_path:path}}",
            serve_media,
            methods=["GET"],
            name=f"storage_media_{self.instance_name}",
            include_in_schema=False,
        )
        logging.getLogger("kirak.storage").info(
            "Storage signed route mounted at %s -> %s (private)", self.url_prefix, self.upload_dir
        )

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Checks upload_dir on the machine this runs on, so it is meaningful in the app's
        own runtime. A missing directory is fine when it can be created: after_mount does."""
        directory = self.upload_dir.resolve()
        if directory.exists() and not directory.is_dir():
            return CheckResult.failed(RESOURCE_NOT_FOUND, f"{directory} exists but is not a directory")
        if not directory.exists():
            parent = next(p for p in directory.parents if p.exists())
            if not os.access(parent, os.W_OK):
                return CheckResult.failed(PERMISSION_DENIED, f"{directory} does not exist and {parent} is not writable")
            return CheckResult.ok(f"{directory} will be created at startup", upload_dir=str(directory))
        if not os.access(directory, os.R_OK | os.W_OK):
            return CheckResult.failed(PERMISSION_DENIED, f"{directory} is not readable and writable")
        if write:
            probe = directory / f"{CHECK_FILE_PREFIX}{uuid.uuid4().hex}"
            try:
                probe.write_bytes(b"kirak check")
                probe.unlink()
            except OSError as exc:
                return CheckResult.failed(PERMISSION_DENIED, f"Could not write a file in {directory}: {exc}")
        return CheckResult.ok(f"{directory} is readable and writable", upload_dir=str(directory))

    def _full_path(self, path: str) -> Path:
        """Resolve logical path to absolute filesystem path, rejecting traversal attempts."""
        resolved = (self.upload_dir / path.lstrip("/")).resolve()
        try:
            resolved.relative_to(self.upload_dir.resolve())
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid file path")
        return resolved

    def _public_url(self, path: str) -> str:
        """Return the permanent (unsigned) URL for a locally stored file."""
        return f"{self.url_prefix}/{path.lstrip('/')}"

    def _url_for(self, path: str, expires: Optional[int] = None) -> str:
        """The URL a caller uses: a signed, expiring URL for a private instance, the
        permanent URL for a public one."""
        if not self.is_private:
            return self._public_url(path)
        query = signing.sign(self.instance_name, path, expires or self._signed_url_ttl())
        return f"{self._public_url(path)}?{query}"

    async def upload(
        self,
        file_bytes: bytes,
        path: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        full = self._full_path(path)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(file_bytes)
        return self._url_for(path)

    async def delete(self, path: str) -> bool:
        # A missing file is already gone, as on S3, GCS and Azure
        self._full_path(path).unlink(missing_ok=True)
        return True

    async def get_url(self, path: str, expires: Optional[int] = None) -> str:
        return self._url_for(path, expires)

    async def read(self, path: str, max_bytes: int) -> Optional[bytes]:
        full = self._full_path(path)
        if not full.is_file():
            return None
        if full.stat().st_size > max_bytes:
            raise file_too_large(path, max_bytes)
        return full.read_bytes()

    async def list_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        base = self._full_path(prefix)
        if not base.exists():
            return []
        results = []
        for p in base.rglob("*"):
            if p.is_file():
                relative = str(p.relative_to(self.upload_dir.resolve())).replace("\\", "/")
                mime, _ = mimetypes.guess_type(str(p))
                stat = p.stat()
                results.append({
                    "path": relative,
                    "size": stat.st_size,
                    "url": self._url_for(relative),
                    "last_modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                    "mime_type": mime or "application/octet-stream",
                })
        return results
