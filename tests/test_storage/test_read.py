# SPDX-License-Identifier: Apache-2.0
"""Reading a stored file's bytes (read_file, for files sent to an AI model): scoped to the caller like
every storage operation, size-capped, and the same for every provider."""
import httpx
import pytest

from kirak.core.exceptions import AuthenticationError, NotFoundError, ValidationError
from kirak.storage.providers.base import StorageProvider
from kirak.storage.services.local import LocalProvider
from kirak.storage.operations.manage import read_file
from kirak.storage.storage import Storage

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
USER = {"role": "user", "user_id": "u7"}


@pytest.fixture()
def storage(tmp_path):
    provider = LocalProvider({"name": "local", "upload_dir": str(tmp_path)})
    s = Storage()
    s._get_provider = lambda name=None: provider
    (tmp_path / "u7").mkdir()
    (tmp_path / "u7" / "shirt.png").write_bytes(PNG)
    (tmp_path / "u8").mkdir()
    (tmp_path / "u8" / "secret.png").write_bytes(PNG)
    return s


async def _read(storage, path, user=USER, max_bytes=1024):
    return await read_file(storage, path, None, max_bytes, user)


async def test_a_user_reads_their_own_file(storage):
    assert await _read(storage, "shirt.png") == PNG  # u7/shirt.png


async def test_a_user_cannot_read_another_users_file(storage):
    with pytest.raises(NotFoundError):
        await _read(storage, "u8/secret.png")  # looked up as u7/u8/secret.png
    with pytest.raises(ValidationError):
        await _read(storage, "../u8/secret.png")


async def test_a_missing_file_is_not_found(storage):
    with pytest.raises(NotFoundError) as exc:
        await _read(storage, "nothing.png")
    assert exc.value.status_code == 404


async def test_a_file_over_the_cap_is_refused(storage):
    with pytest.raises(ValidationError, match="larger than"):
        await _read(storage, "shirt.png", max_bytes=10)


async def test_a_guest_is_refused(storage):
    with pytest.raises(AuthenticationError):
        await _read(storage, "shirt.png", user={"role": "guest"})


class _UrlProvider(StorageProvider):
    """A provider with no read of its own: the base class reads through a short-lived URL."""
    TYPE_NAME = "fake"

    def __init__(self, transport):
        super().__init__({"name": "fake"})
        self.transport = transport
        self.asked = []

    async def upload(self, file_bytes, path, content_type="application/octet-stream"):
        raise NotImplementedError

    async def delete(self, path):
        raise NotImplementedError

    async def get_url(self, path, expires=None):
        self.asked.append((path, expires))
        return f"https://files.example.com/{path}?sig=x"

    async def list_files(self, prefix=""):
        return []


@pytest.fixture()
def url_provider(monkeypatch):
    def answer(request):
        if request.url.path == "/u7/shirt.png":
            return httpx.Response(200, content=PNG)
        return httpx.Response(404)

    transport = httpx.MockTransport(answer)
    real_client = httpx.AsyncClient
    monkeypatch.setattr("kirak.storage.providers.base.httpx.AsyncClient",
                        lambda **kw: real_client(transport=transport, **kw))
    return _UrlProvider(transport)


async def test_the_base_read_fetches_a_short_lived_url(url_provider):
    assert await url_provider.read("u7/shirt.png", 1024) == PNG
    path, expires = url_provider.asked[0]
    assert path == "u7/shirt.png" and 0 < expires <= 300


async def test_the_base_read_reports_a_missing_file_and_the_cap(url_provider):
    assert await url_provider.read("u7/none.png", 1024) is None
    with pytest.raises(ValidationError, match="larger than"):
        await url_provider.read("u7/shirt.png", 10)
