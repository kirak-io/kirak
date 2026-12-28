# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every built-in vector provider (store and embedding) passes the static provider contract check."""
import pytest

from kirak.core.providers import assert_provider_conforms
from kirak.vector.providers.base import EmbeddingProvider, VectorStoreProvider
from kirak.vector.providers.registry import EMBEDDING_BUILTINS, STORE_BUILTINS, create_vector_registries

REGISTRIES = create_vector_registries()
CASES = [("store", name, VectorStoreProvider) for name in STORE_BUILTINS] + \
        [("embedding", name, EmbeddingProvider) for name in EMBEDDING_BUILTINS]


@pytest.mark.parametrize("category, type_name, base", CASES, ids=[f"{c}:{t}" for c, t, _ in CASES])
def test_builtin_conforms(category, type_name, base):
    cls = REGISTRIES[category].resolve(type_name)
    assert_provider_conforms(cls, base)
    assert cls.TYPE_NAME == type_name


def test_every_v1_provider_is_built_in():
    assert set(STORE_BUILTINS) == {"pinecone", "s3_vectors"}
    assert set(EMBEDDING_BUILTINS) == {"openai", "google", "ollama"}


class TestProviderTiming:
    """Vector providers report their time to monitoring (provider_duration_ms), like every other
    module's providers, and a provider's nested calls are not counted twice."""

    async def test_store_call_is_recorded_once(self, server, monkeypatch):
        from types import SimpleNamespace

        import kirak.core.providers as providers_module
        import kirak.vector.providers.pinecone as pinecone_module
        from kirak.core.utils.provider_timing import consume_provider_time, reset_provider_time
        from kirak.vector.providers.pinecone import PineconeStoreProvider
        from tests.test_vector.test_pinecone import _FakePinecone

        server(_FakePinecone())
        provider = PineconeStoreProvider({"name": "pine", "api_key": "k"})
        await provider.create_index("docs", 3)
        provider._hosts.clear()

        real_request = pinecone_module.request_json
        clock = SimpleNamespace(now=0.0)

        async def slow_request(*args, **kwargs):
            clock.now += 0.1
            return await real_request(*args, **kwargs)

        monkeypatch.setattr(pinecone_module, "request_json", slow_request)
        monkeypatch.setattr(providers_module, "time", SimpleNamespace(perf_counter=lambda: clock.now))
        reset_provider_time()
        # Two HTTP calls: resolve the host (describe), then query -- 100 ms each.
        await provider.query("docs", [1.0, 0.0, 0.0])
        total_ms = consume_provider_time()

        # Counted once. If the host lookup called the public describe_index, that nested
        # call would be timed as well and the total would be 300 ms.
        assert total_ms == pytest.approx(200.0)

    def test_every_builtin_is_timed(self):
        from kirak.core.providers import TimedProviderMixin
        for category, type_name, base in CASES:
            cls = REGISTRIES[category].resolve(type_name)
            assert issubclass(cls, TimedProviderMixin), type_name
