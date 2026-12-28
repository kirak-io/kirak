# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Credential checks of the vector store and embedding providers. HTTP goes to the in-process
server fixture (conftest.py); S3 Vectors requests are checked by tests.aws_fake.JsonStub."""
from datetime import datetime, timezone

import httpx
import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError
from kirak.vector.providers.embedding_google import GoogleEmbeddingProvider
from kirak.vector.providers.embedding_ollama import OllamaEmbeddingProvider
from kirak.vector.providers.embedding_openai import OpenAIEmbeddingProvider
from kirak.vector.providers.pinecone import PineconeStoreProvider
from kirak.vector.providers.s3_vectors import S3VectorsStoreProvider
from tests.aws_fake import JsonStub as Stubber

KEY = "pk-test-0123456789abcdef"


def _json(status, body):
    return httpx.Response(status, json=body)


class TestPinecone:
    async def test_lists_indexes(self, server):
        srv = server(_json(200, {"indexes": [{"name": "kb"}, {"name": "docs"}]}))
        result = await PineconeStoreProvider({"api_key": KEY}).check()
        assert (result.status, result.detail) == (pc.OK, {"indexes": 2})
        request = srv.requests[0]
        assert (request.method, str(request.url)) == ("GET", "https://api.pinecone.io/indexes")
        assert request.headers["Api-Key"] == KEY

    async def test_rejected_key(self, server):
        server(_json(401, {"error": {"code": "UNAUTHENTICATED", "message": f"Invalid API Key {KEY}"}}))
        result = await PineconeStoreProvider({"api_key": KEY}).check()
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "UNAUTHENTICATED")
        assert KEY not in repr(result)

    async def test_no_retries(self, server):
        srv = server(_json(503, {}))
        result = await PineconeStoreProvider({"api_key": KEY}).check()
        assert result.code == pc.CHECK_INCONCLUSIVE
        assert len(srv.requests) == 1

    async def test_timeout(self, server):
        server(httpx.ReadTimeout("slow"))
        assert (await PineconeStoreProvider({"api_key": KEY}).check()).code == pc.PROVIDER_TIMEOUT


class TestOpenAI:
    def _provider(self, **config):
        return OpenAIEmbeddingProvider({"api_key": KEY, "model": "text-embedding-3-small", **config})

    async def test_model_available(self, server):
        srv = server(_json(200, {"data": [{"id": "gpt-4o"}, {"id": "text-embedding-3-small"}]}))
        assert (await self._provider().check()).status == pc.OK
        assert str(srv.requests[0].url) == "https://api.openai.com/v1/models"
        assert srv.requests[0].headers["Authorization"] == f"Bearer {KEY}"

    async def test_model_missing(self, server):
        server(_json(200, {"data": [{"id": "gpt-4o"}]}))
        result = await self._provider().check()
        assert (result.status, result.code) == (pc.FAILED, pc.RESOURCE_NOT_FOUND)

    async def test_rejected_key_keeps_the_code_not_the_echoed_key(self, server):
        body = {"error": {"code": "invalid_api_key", "message": "Incorrect API key provided: pk-tes***cdef"}}
        server(_json(401, body))
        result = await self._provider().check()
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "invalid_api_key")
        assert "pk-tes" not in repr(result)

    async def test_compatible_server_without_models_endpoint(self, server):
        srv = server(_json(404, {}))
        result = await self._provider(base_url="https://llm.example.com/v1/").check()
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)
        assert str(srv.requests[0].url) == "https://llm.example.com/v1/models"


class TestGoogle:
    def _provider(self):
        return GoogleEmbeddingProvider({"api_key": KEY, "model": "gemini-embedding-001"})

    async def test_model_available(self, server):
        srv = server(_json(200, {"name": "models/gemini-embedding-001"}))
        assert (await self._provider().check()).status == pc.OK
        request = srv.requests[0]
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001"
        assert request.headers["x-goog-api-key"] == KEY

    async def test_invalid_key_is_a_400(self, server):
        server(_json(400, {"error": {"code": 400, "message": "API key not valid.", "status": "INVALID_ARGUMENT",
                                     "details": [{"reason": "API_KEY_INVALID"}]}}))
        result = await self._provider().check()
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "API_KEY_INVALID")

    @pytest.mark.parametrize("status,code", [(404, pc.RESOURCE_NOT_FOUND), (403, pc.PERMISSION_DENIED)])
    async def test_other_failures(self, server, status, code):
        server(_json(status, {"error": {"status": "X"}}))
        assert (await self._provider().check()).code == code


class TestOllama:
    def _provider(self, model="nomic-embed-text"):
        return OllamaEmbeddingProvider({"model": model, "base_url": "http://gpu-box:11434/"})

    @pytest.mark.parametrize("model", ["nomic-embed-text", "nomic-embed-text:latest"])
    async def test_model_pulled(self, server, model):
        srv = server(_json(200, {"models": [{"name": "nomic-embed-text:latest"}]}))
        assert (await self._provider(model).check()).status == pc.OK
        assert str(srv.requests[0].url) == "http://gpu-box:11434/api/tags"

    async def test_model_not_pulled(self, server):
        server(_json(200, {"models": [{"name": "llama3:8b"}]}))
        result = await self._provider().check()
        assert result.code == pc.RESOURCE_NOT_FOUND
        assert "ollama pull nomic-embed-text" in result.message

    async def test_server_down(self, server):
        server(httpx.ConnectError("All connection attempts failed"))
        assert (await self._provider().check()).code == pc.PROVIDER_UNREACHABLE


class TestS3Vectors:
    def _provider(self, **config):
        return S3VectorsStoreProvider({"bucket": "kb-vectors", "region": "us-east-1",
                                       "access_key_id": "AKIDTEST", "secret_access_key": "secret", **config})

    async def test_bucket_readable(self):
        provider = self._provider()
        with Stubber(provider._client) as stub:
            stub.add_response("get_vector_bucket", {"vectorBucket": {
                "vectorBucketName": "kb-vectors", "creationTime": datetime(2026, 9, 1, tzinfo=timezone.utc),
                "vectorBucketArn": "arn:aws:s3vectors:us-east-1:123456789012:bucket/kb-vectors"}},
                {"vectorBucketName": "kb-vectors"})
            result = await provider.check()
            stub.assert_no_pending_responses()
        assert (result.status, result.detail) == (pc.OK, {"bucket": "kb-vectors", "region": "us-east-1"})

    @pytest.mark.parametrize("error,code", [
        ("NotFoundException", pc.RESOURCE_NOT_FOUND),
        ("AccessDeniedException", pc.PERMISSION_DENIED),
        ("UnrecognizedClientException", pc.CREDENTIALS_INVALID),
    ])
    async def test_aws_errors(self, error, code):
        provider = self._provider()
        with Stubber(provider._client) as stub:
            stub.add_client_error("get_vector_bucket", service_error_code=error)
            assert (await provider.check()).code == code

    def test_half_a_key_pair_is_refused_when_built(self):
        with pytest.raises(ConfigurationError, match="missing: secret_access_key"):
            self._provider(secret_access_key=None)
