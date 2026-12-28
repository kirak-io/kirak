# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""OpenAI, Google and Ollama embedding providers -- request shapes, batching, retries."""
import json
from types import SimpleNamespace

import httpx
import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import VectorManifest
from kirak.core.providers import assert_provider_conforms
from kirak.vector import Vector
from kirak.vector.providers import EmbeddingProvider, _http
from kirak.vector.providers.embedding_google import GoogleEmbeddingProvider
from kirak.vector.providers.embedding_ollama import OllamaEmbeddingProvider
from kirak.vector.providers.embedding_openai import OpenAIEmbeddingProvider

USER = {"role": "user", "user_id": "42"}


def _openai_reply(request):
    texts = json.loads(request.content)["input"]
    # Reversed on purpose: the provider must order by "index", not by position.
    data = [{"index": i, "embedding": [float(len(t)), float(i)]} for i, t in enumerate(texts)]
    return httpx.Response(200, json={"data": list(reversed(data))})


def _google_reply(request):
    requests = json.loads(request.content)["requests"]
    return httpx.Response(200, json={"embeddings": [{"values": [float(len(r["content"]["parts"][0]["text"]))]}
                                                    for r in requests]})


def _ollama_reply(request):
    return httpx.Response(200, json={"embeddings": [[float(len(t))] for t in json.loads(request.content)["input"]]})


def _google_quota_error(retry_delay):
    details = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": "PerMinute"}]}]
    if retry_delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay})
    return {"error": {"code": 429, "message": "Quota exceeded for metric", "status": "RESOURCE_EXHAUSTED",
                      "details": details}}


def _openai(**config):
    return OpenAIEmbeddingProvider({"name": "oa", "model": "text-embedding-3-small", "api_key": "sk-test", **config})


def _google(**config):
    return GoogleEmbeddingProvider({"name": "g", "model": "gemini-embedding-001", "api_key": "g-key", **config})


def _ollama(**config):
    return OllamaEmbeddingProvider({"name": "local", "model": "nomic-embed-text", **config})


class TestContracts:
    @pytest.mark.parametrize("cls", [OpenAIEmbeddingProvider, GoogleEmbeddingProvider, OllamaEmbeddingProvider])
    def test_conforms(self, cls):
        assert_provider_conforms(cls, EmbeddingProvider)

    @pytest.mark.parametrize("make", [_openai, _google, _ollama])
    def test_model_required(self, make):
        with pytest.raises(ConfigurationError, match="missing: model"):
            make(model="")

    @pytest.mark.parametrize("make", [_openai, _google])
    def test_api_key_required(self, make):
        with pytest.raises(ConfigurationError, match="missing: api_key"):
            make(api_key=None)

    @pytest.mark.parametrize("make, limit", [(_openai, 2048), (_google, 100)])
    def test_batch_size_capped_at_the_api_limit(self, make, limit):
        make(batch_size=limit)
        with pytest.raises(ConfigurationError, match=f"limit of {limit}"):
            make(batch_size=limit + 1)

    @pytest.mark.parametrize("key, value", [("batch_size", 0), ("batch_size", True), ("max_retries", -1)])
    def test_bad_integer_settings(self, key, value):
        with pytest.raises(ConfigurationError, match=key):
            _ollama(**{key: value})


class TestRequests:
    async def test_openai(self, server):
        srv = server(_openai_reply)
        result = await _openai(dimensions=256).embed_documents(["a", "bbb"])
        assert result == [[1.0, 0.0], [3.0, 1.0]]
        request = srv.requests[0]
        assert str(request.url) == "https://api.openai.com/v1/embeddings"
        assert request.headers["authorization"] == "Bearer sk-test"
        assert srv.bodies()[0] == {"model": "text-embedding-3-small", "input": ["a", "bbb"],
                                   "encoding_format": "float", "dimensions": 256}

    async def test_openai_compatible_base_url(self, server):
        srv = server(_openai_reply)
        await _openai(base_url="https://llm.example.com/v1/").embed_query("x")
        assert str(srv.requests[0].url) == "https://llm.example.com/v1/embeddings"

    async def test_google_task_types(self, server):
        srv = server(_google_reply)
        provider = _google(model="models/gemini-embedding-001", dimensions=768)
        assert await provider.embed_query("abc") == [3.0]
        assert await provider.embed_documents(["a", "bb"]) == [[1.0], [2.0]]
        assert str(srv.requests[0].url) == (
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:batchEmbedContents"
        )
        assert srv.requests[0].headers["x-goog-api-key"] == "g-key"
        query, docs = srv.bodies()
        assert query["requests"] == [{
            "model": "models/gemini-embedding-001",
            "content": {"parts": [{"text": "abc"}]},
            # Top level; batchEmbedContents ignores them nested in embedContentConfig.
            "taskType": "RETRIEVAL_QUERY",
            "outputDimensionality": 768,
        }]
        assert {r["taskType"] for r in docs["requests"]} == {"RETRIEVAL_DOCUMENT"}

    async def test_ollama(self, server):
        srv = server(_ollama_reply)
        assert await _ollama().embed_documents(["abcd"]) == [[4.0]]
        assert str(srv.requests[0].url) == "http://localhost:11434/api/embed"
        assert srv.bodies()[0] == {"model": "nomic-embed-text", "input": ["abcd"]}
        assert "authorization" not in srv.requests[0].headers


class TestBatching:
    async def test_documents_split_into_batches_in_order(self, server):
        srv = server(_ollama_reply)
        result = await _ollama(batch_size=2).embed_documents(["a", "bb", "ccc", "dddd", "eeeee"])
        assert result == [[1.0], [2.0], [3.0], [4.0], [5.0]]
        assert [b["input"] for b in srv.bodies()] == [["a", "bb"], ["ccc", "dddd"], ["eeeee"]]

    async def test_count_mismatch_is_an_error(self, server):
        server(httpx.Response(200, json={"embeddings": [[1.0]]}))
        with pytest.raises(KirakException) as exc_info:
            await _ollama().embed_documents(["a", "b"])
        assert exc_info.value.code == "EMBEDDING_ERROR"


class TestRetries:
    async def test_rate_limit_retried_honouring_retry_after(self, server):
        srv = server(httpx.Response(429, headers={"retry-after": "2"}), _openai_reply)
        assert await _openai().embed_query("hi") == [2.0, 0.0]
        assert len(srv.requests) == 2
        assert srv.sleeps == [2.0]

    async def test_server_errors_back_off_exponentially_then_fail(self, server):
        srv = server(httpx.Response(503, json={"error": {"message": "overloaded"}}))
        with pytest.raises(KirakException) as exc_info:
            await _openai(max_retries=3).embed_query("hi")
        assert len(srv.requests) == 4
        assert srv.sleeps == [1.0, 2.0, 4.0]
        assert exc_info.value.code == "EMBEDDING_ERROR"
        assert (exc_info.value.status_code, exc_info.value.details["provider_status"]) == (502, 503)
        assert "overloaded" in exc_info.value.details["reason"]

    async def test_connection_error_retried(self, server):
        srv = server(httpx.ConnectError("refused"), _ollama_reply)
        assert await _ollama().embed_query("abc") == [3.0]
        assert len(srv.requests) == 2

    async def test_connection_error_after_retries_is_an_embedding_error(self, server):
        server(httpx.ConnectError("refused"))
        with pytest.raises(KirakException) as exc_info:
            await _ollama(max_retries=0).embed_query("abc")
        assert (exc_info.value.code, exc_info.value.status_code) == ("EMBEDDING_ERROR", 502)
        assert exc_info.value.details == {"kind": "unavailable", "reason": "request failed"}

    async def test_client_error_not_retried(self, server):
        srv = server(httpx.Response(400, json={"error": "model 'x' not found"}))
        with pytest.raises(KirakException) as exc_info:
            await _ollama().embed_query("abc")
        assert len(srv.requests) == 1
        assert exc_info.value.status_code == 400
        assert "model 'x' not found" in exc_info.value.details["reason"]

    # A 429 for an exhausted quota fails fast instead of backing off like a rate limit.
    async def test_openai_exhausted_quota_not_retried(self, server):
        srv = server(httpx.Response(429, json={"error": {
            "message": "You exceeded your current quota", "type": "insufficient_quota", "code": "insufficient_quota",
        }}))
        with pytest.raises(KirakException) as exc_info:
            await _openai().embed_query("hi")
        assert len(srv.requests) == 1
        assert srv.sleeps == []
        assert exc_info.value.details["provider_status"] == 429
        assert "exceeded your current quota" in exc_info.value.details["reason"]

    @pytest.mark.parametrize("retry_delay", [None, "34s"])
    async def test_google_quota_not_retried_without_a_short_retry_delay(self, server, retry_delay):
        srv = server(httpx.Response(429, json=_google_quota_error(retry_delay)))
        with pytest.raises(KirakException) as exc_info:
            await _google().embed_query("hi")
        assert len(srv.requests) == 1
        assert srv.sleeps == []
        assert "Quota exceeded" in exc_info.value.details["reason"]

    async def test_google_quota_retried_after_its_retry_delay(self, server):
        srv = server(httpx.Response(429, json=_google_quota_error("5.5s")), _google_reply)
        assert await _google().embed_query("abc") == [3.0]
        assert srv.sleeps == [5.5]

    async def test_backoff_is_capped(self, server):
        srv = server(httpx.Response(503))
        with pytest.raises(KirakException):
            await _openai(max_retries=7).embed_query("hi")
        assert srv.sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, _http.BACKOFF_MAX_SECONDS, _http.BACKOFF_MAX_SECONDS]

    async def test_a_retry_after_beyond_the_cap_fails_fast(self, server):
        srv = server(httpx.Response(429, headers={"retry-after": "999"}))
        with pytest.raises(KirakException) as exc_info:
            await _openai().embed_query("hi")
        assert len(srv.requests) == 1 and srv.sleeps == []
        assert exc_info.value.details["kind"] == "unavailable"


class TestThroughTheModule:
    async def test_builtin_type_selected_from_kirak_json_with_env_secret(self, server, monkeypatch):
        monkeypatch.setenv("KIRAK_VECTOR_EMBEDDING_OPENAI_API_KEY", "sk-env")
        srv = server(_openai_reply)
        manifest = VectorManifest(embedding={
            "default_provider": "openai",
            "providers": {"openai": {"type": "openai", "model": "text-embedding-3-small"}},
        })
        module = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
        for provider_set in module.provider_sets():
            provider_set.validate()

        result = await module.embed({"text": "hello"}, current_user=USER)
        assert result["data"] == {"embedding": [5.0, 0.0], "dimensions": 2}
        assert srv.requests[0].headers["authorization"] == "Bearer sk-env"

    def test_api_key_in_kirak_json_rejected(self):
        manifest = VectorManifest(embedding={
            "default_provider": "g",
            "providers": {"g": {"type": "google", "model": "gemini-embedding-001", "api_key": "inline"}},
        })
        module = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
        with pytest.raises(ConfigurationError, match="must come from environment variables"):
            module._get_embedding_provider()
