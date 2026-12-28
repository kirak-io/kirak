# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Storage module -- main class providing file and image upload via the Kirak facade."""

from typing import Any, Dict, List, Optional

from ..core.base_module import BaseModule
from ..core.providers import ProviderSet
from .providers.registry import create_storage_registry

ENV_PREFIX = "KIRAK_STORAGE"
LOCAL_PROVIDER_TYPE = "local"
# Room for the multipart form (boundaries, headers, other fields) around an uploaded file
MULTIPART_ALLOWANCE_BYTES = 1024 * 1024


class Storage(BaseModule):
    """
    Optional storage module for Kirak.

    Provides file and image upload with Local, AWS S3 and S3-compatible (Wasabi, R2,
    DigitalOcean Spaces, Cubbit, OVHcloud, Backblaze B2), Google Cloud Storage and Azure Blob
    backends.
    Follows the same lazy-loading and hook patterns as Notifications and Payments.

    kirak.json declares the active provider instances and the default:

        "storage": {
            "default_provider": "main",
            "providers": {
                "main":  {"type": "aws", "aws_bucket": "app-assets"},
                "local": {"type": "local", "upload_dir": "assets/media"}
            }
        }

    Every operation takes an optional "provider" (an instance name); omitted means
    default_provider. Secrets come from KIRAK_STORAGE_<INSTANCE>_<FIELD>.

    Access via: kirak.storage
    Install:    pip install kirak[storage]

    Quick start:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": "photo.jpg",
            "path": "images/avatars/user_1.jpg",
            "thumbnails": [
                {"name": "sm", "width": 100, "height": 100},
                {"name": "md", "width": 300, "height": 300},
            ],
        })
        # result["data"]["original"]          -> URL of the processed original
        # result["data"]["thumbnails"]["sm"]  -> URL of 100x100 thumbnail

        result = await kirak.storage.upload_file({
            "file": file_bytes,
            "filename": "report.pdf",
            "path": "files/documents/report.pdf",
        })
        # result["data"]["url"]  -> URL of the uploaded file
    """

    def __init__(self, auth=None, kirak_instance=None):
        self._config = None
        self._kirak_instance = kirak_instance
        super().__init__(slug="storage", auth=auth)
        self._registry = create_storage_registry()
        self._providers = self._build_provider_set()

    def _setup_module(self) -> None:
        self.model_name = "storage"
        self.slug = "storage"
        self._default_model = "storage"

        from .operations.upload_image import _upload_image
        from .operations.upload_file import _upload_file
        from .operations.manage import _delete, _get_url, _list

        self.operations = {
            "_upload_image": _upload_image,
            "_upload_file": _upload_file,
            "_delete": _delete,
            "_get_url": _get_url,
            "_list": _list,
        }

    def after_mount(self, app) -> None:
        """Let every local-type instance mount its static files at /media/<name>."""
        for name in self._providers.names_of_type(LOCAL_PROVIDER_TYPE):
            self._providers.get(name).after_mount(app)

    def body_size_limits(self) -> Dict[str, int]:
        """The upload routes take a file up to image_max_size / file_max_size, more than the
        default body limit; the multipart form around it needs a little room on top."""
        from .processors.file_validator import parse_size_string
        return {
            "/upload/image": parse_size_string(self.config.image_max_size) + MULTIPART_ALLOWANCE_BYTES,
            "/upload/file": parse_size_string(self.config.file_max_size) + MULTIPART_ALLOWANCE_BYTES,
        }

    def provider_sets(self) -> list:
        return [self._providers]

    async def close(self) -> None:
        """Close every provider instance created so far. Called on app shutdown."""
        for provider in self._providers.created():
            try:
                await provider.close()
            except Exception:  # one provider must not keep the others open
                self.logger.exception("Closing storage provider '%s' failed", provider.instance_name)

    async def purge_account(self, user_id: Any) -> None:
        """Every file under the user's own prefix ("{user_id}/", where scope_path keeps a user's
        files), in every instance. Files an admin or the system stored elsewhere are the app's."""
        for name in self._providers.names:
            provider = self._providers.get(name)
            for item in await provider.list_files(f"{user_id}/"):
                await provider.delete(item["path"])

    def register_provider(self, type_name: str, cls=None):
        """
        Register a custom StorageProvider subclass under a type name, usable as
        "type" in kirak.json. Call from on_kirak_ready. Omit cls to use as a decorator.
        """
        return self._registry.register(type_name, cls)

    # -- Config (lazy) ----------------------------------------------------------

    @property
    def config(self):
        """Lazy-load configuration on first access: non-secrets from manifest, secrets from env."""
        if self._config is None:
            from kirak.core.merged_config import MergedConfig
            self._config = MergedConfig(self._manifest_section(), None)
        return self._config

    def _manifest_section(self):
        from kirak.core.manifest import StorageManifest
        if self._kirak_instance and hasattr(self._kirak_instance, "manifest"):
            return self._kirak_instance.manifest.storage
        return StorageManifest()

    # -- Providers (lazy) ------------------------------------------------------

    def _build_provider_set(self) -> ProviderSet:
        manifest = self._manifest_section()
        return ProviderSet(
            self._registry,
            manifest.default_provider,
            manifest.providers,
            module=self,
            env_prefix=ENV_PREFIX,
        )

    def _get_provider(self, name=None):
        """Return the named provider instance, or the default when name is None."""
        return self._providers.get(name)

    # -- Public API ------------------------------------------------------------

    async def upload_image(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Upload and process an image.

        Pipeline: validate -> compress -> resize -> upload original -> generate thumbnails

        Args:
            params: {
                "file": bytes (required),
                "path": str (required) -- logical storage path,
                "filename": str (default "image.jpg"),
                "thumbnails": None | True | list of {"name", "width", "height"},
                "background_tasks": FastAPI BackgroundTasks instance, required for
                    thumbnail_mode "background",
                "provider": str (optional) -- provider instance name; default_provider if omitted,
            }

        Returns:
            create_success_response(data={"original": url, "thumbnails": {...}, "provider": name})

        Example:
            result = await kirak.storage.upload_image({
                "file": file_bytes,
                "path": "images/avatars/user_1.jpg",
                "thumbnails": [{"name": "sm", "width": 100, "height": 100}],
            })
        """
        return await self.dispatch(
            self.model_name,
            "upload_image",
            {
                "file": params["file"],
                "filename": params.get("filename", "image.jpg"),
                "path": params["path"],
                "thumbnails": params.get("thumbnails"),
                "background_tasks": params.get("background_tasks"),
                "provider": params.get("provider"),
            },
        )

    async def upload_file(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Upload a document or binary file.

        Args:
            params: {
                "file": bytes (required),
                "path": str (required) -- logical storage path,
                "filename": str (default "file"),
            }

        Returns:
            create_success_response(data={"url": url, "filename": str, "size": int,
                                          "mime_type": str, "provider": name})

        Example:
            result = await kirak.storage.upload_file({
                "file": file_bytes,
                "path": "files/documents/report.pdf",
                "filename": "report.pdf",
            })
        """
        return await self.dispatch(
            self.model_name,
            "upload_file",
            {
                "file": params["file"],
                "filename": params.get("filename", "file"),
                "path": params["path"],
                "provider": params.get("provider"),
            },
        )

    async def delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Delete a file from storage.

        Args:
            params: {
                "path": str (required) -- logical path of the file to delete,
                "with_thumbnails": bool (default False) -- also delete thumbnail variants,
                "provider": str (optional) -- the instance that holds the file,
            }
        """
        return await self.dispatch(
            self.model_name,
            "delete",
            {
                "path": params["path"],
                "with_thumbnails": params.get("with_thumbnails", False),
                "provider": params.get("provider"),
            },
        )

    async def get_url(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get the URL for a stored file.

        A private instance (the default) returns a signed URL that expires; a public instance
        returns a permanent URL. Pass "expires" to set the lifetime in seconds, or rely on
        storage.signed_url_ttl.

        Args:
            params: {
                "path": str (required) -- logical storage path,
                "expires": int (optional) -- lifetime in seconds of the signed URL,
                "provider": str (optional) -- the instance that holds the file,
            }
        """
        return await self.dispatch(
            self.model_name,
            "get_url",
            {"path": params["path"], "expires": params.get("expires"), "provider": params.get("provider")},
        )

    async def list(self, params: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        List files under a path prefix.

        Args:
            params: {
                "prefix": str (default "") -- path prefix to list,
                "provider": str (optional) -- the instance to list,
            }
        """
        params = params or {}
        return await self.dispatch(
            self.model_name,
            "list",
            {"prefix": params.get("prefix", ""), "provider": params.get("provider")},
        )

    def router(self) -> Any:
        from .router import get_router
        return get_router(self)
