"""
14. Custom Storage Provider -- Extending the Storage Module

Adds a new storage type without modifying Kirak. This one keeps files in memory,
which is useful for tests and demos; swap the dict for your backend's SDK.

A storage provider subclasses StorageProvider and implements four methods:

    upload(file_bytes, path, content_type) -> url
    delete(path)                           -> bool
    get_url(path, expires)                 -> url
    list_files(prefix)                     -> [{"path", "size", ...}]

and declares two class attributes:

    TYPE_NAME      the "type" used in kirak.json
    SECRET_FIELDS  config fields read from env vars (never from kirak.json)

The class is registered in on_kirak_ready, which runs before provider config is
validated. kirak.json then lists instances of it. Two instances of one type work
independently, and callers pick one with "provider":

    {
      "modules": ["storage"],
      "storage": {
        "default_provider": "scratch",
        "providers": {
          "scratch": {"type": "memory"},
          "cache":   {"type": "memory"}
        }
      }
    }

    POST /storage/upload/file   form fields: file, path, provider=cache

Upload responses include "provider" -- keep it next to the path, because delete,
get_url and list need it for files that are not on the default instance.

See docs/contributing/adding-a-provider.md for the contract, entry points
(publishing this as a pip package) and testing.

Prerequisites:
    pip install "kirak[storage]"
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from kirak import create_kirak_app
from kirak.storage.providers.base import StorageProvider

logging.basicConfig(level=logging.INFO)


class MemoryStorageProvider(StorageProvider):
    """Stores files in a per-instance dict. Contents are lost when the process exits."""

    TYPE_NAME = "memory"
    SECRET_FIELDS = ()

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        super().__init__(config, storage)
        # One dict per instance: "scratch" and "cache" never see each other's files.
        self._files: Dict[str, Tuple[bytes, str]] = {}

    def _url(self, path: str) -> str:
        return f"memory://{self.instance_name}/{path.lstrip('/')}"

    async def upload(self, file_bytes: bytes, path: str,
                     content_type: str = "application/octet-stream") -> str:
        self._files[path.lstrip("/")] = (file_bytes, content_type)
        return self._url(path)

    async def delete(self, path: str) -> bool:
        return self._files.pop(path.lstrip("/"), None) is not None

    async def get_url(self, path: str, expires: Optional[int] = None) -> str:
        # A real provider should honour self.visibility: a private instance returns a URL
        # that expires (expires, or self._signed_url_ttl()), a public one a permanent URL.
        # This in-memory demo has no signing, so it ignores both.
        return self._url(path)

    async def list_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        prefix = prefix.lstrip("/")
        return [
            {"path": path, "size": len(data), "url": self._url(path), "mime_type": mime}
            for path, (data, mime) in sorted(self._files.items())
            if path.startswith(prefix)
        ]


async def on_kirak_ready(kirak):
    kirak.storage.register_provider("memory", MemoryStorageProvider)


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


@app.get("/")
async def index():
    return {
        "example": "13_custom_storage_provider",
        "try": "POST /storage/upload/file (Bearer token) with form fields file, path, provider",
    }


if __name__ == "__main__":
    import uvicorn

    print("Custom Storage Provider Example")
    print("Docs: http://localhost:8000/docs")
    print("Add to kirak.json: storage.default_provider = 'scratch' and")
    print("  storage.providers = {'scratch': {'type': 'memory'}, 'cache': {'type': 'memory'}}")
    uvicorn.run("custom_storage_provider:app", host="0.0.0.0", port=8000, reload=True)
