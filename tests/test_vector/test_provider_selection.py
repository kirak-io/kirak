# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Store and embedding provider contracts, registries, selection and secrets."""
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import VectorManifest
from kirak.core.providers import assert_provider_conforms, provider_problems
from kirak.vector import Vector
from kirak.vector.providers import EmbeddingProvider, VectorStoreProvider


class _FakeStore(VectorStoreProvider):
    TYPE_NAME = "fake_store"
    SECRET_FIELDS = ("api_key",)

    async def create_index(self, name, dimensions, metric="cosine", **kwargs):
        return {"name": name, "dimensions": dimensions, "metric": metric}

    async def delete_index(self, name):
        return None

    async def list_indexes(self):
        return []

    async def describe_index(self, name):
        return {"name": name, "dimensions": 3, "metric": "cosine"}

    async def upsert(self, index, vectors, namespace=None):
        return {"upserted": len(vectors)}

    async def delete(self, index, ids=None, filter=None, namespace=None):
        return {"deleted": len(ids or [])}

    async def fetch(self, index, ids, namespace=None):
        return []

    async def query(self, index, vector, top_k=10, filter=None, namespace=None):
        return []


class _FakeEmbedding(EmbeddingProvider):
    TYPE_NAME = "fake_embedding"

    async def embed_query(self, text):
        return [0.1, 0.2, 0.3]

    async def embed_documents(self, texts):
        return [[0.1, 0.2, 0.3] for _ in texts]


class _IncompleteStore(VectorStoreProvider):
    TYPE_NAME = "incomplete_store"

    async def query(self, index, vector, top_k=10, filter=None, namespace=None):
        return []


TWO_STORES = {
    "default_provider": "primary",
    "providers": {"primary": {"type": "fake_store"}, "backup": {"type": "fake_store"}},
}
ONE_EMBEDDING = {"default_provider": "emb", "providers": {"emb": {"type": "fake_embedding"}}}


def _vector(store=None, embedding=None):
    manifest = VectorManifest(store=store or {}, embedding=embedding or {})
    module = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
    module.register_provider("store", "fake_store", _FakeStore)
    module.register_provider("embedding", "fake_embedding", _FakeEmbedding)
    return module


def _validate(module):
    for provider_set in module.provider_sets():
        provider_set.validate()
    module.validate_startup()


class TestContracts:
    def test_stub_store_conforms(self):
        assert_provider_conforms(_FakeStore, VectorStoreProvider)

    def test_stub_embedding_conforms(self):
        assert_provider_conforms(_FakeEmbedding, EmbeddingProvider)

    def test_missing_store_methods_are_reported(self):
        problems = provider_problems(_IncompleteStore, VectorStoreProvider)
        assert any("describe_index" in p and "upsert" in p for p in problems)

    def test_store_class_does_not_conform_as_embedding(self):
        assert provider_problems(_FakeStore, EmbeddingProvider) == ["must subclass EmbeddingProvider"]

    def test_instance_name_falls_back_to_type(self):
        assert _FakeEmbedding({}).instance_name == "fake_embedding"
        assert _FakeEmbedding({"name": "emb"}).instance_name == "emb"

    def test_require_names_the_config_section(self):
        with pytest.raises(ConfigurationError) as exc_info:
            _FakeStore({"name": "pine"})._require("region")
        assert exc_info.value.details["config_key"] == "vector.store.providers.pine"


class TestStartupValidation:
    def test_enabled_module_without_providers_fails(self):
        with pytest.raises(ConfigurationError, match="vector.store and/or vector.embedding"):
            _validate(_vector())

    def test_store_only_is_valid(self):
        _validate(_vector(store=TWO_STORES))

    def test_embedding_only_is_valid(self):
        _validate(_vector(embedding=ONE_EMBEDDING))

    def test_default_must_be_listed(self):
        bad = {"default_provider": "missing", "providers": {"primary": {"type": "fake_store"}}}
        with pytest.raises(ConfigurationError, match="default_provider 'missing'"):
            _validate(_vector(store=bad))

    def test_unknown_type_fails(self):
        bad = {"default_provider": "p", "providers": {"p": {"type": "no_such_store"}}}
        with pytest.raises(ConfigurationError, match="unknown type 'no_such_store'"):
            _validate(_vector(store=bad))


class TestSelection:
    def test_default_when_no_name(self):
        module = _vector(store=TWO_STORES)
        assert module._get_store_provider().instance_name == "primary"

    def test_named_instance(self):
        module = _vector(store=TWO_STORES)
        assert module._get_store_provider("backup").instance_name == "backup"

    def test_instances_are_cached(self):
        module = _vector(store=TWO_STORES)
        assert module._get_store_provider("backup") is module._get_store_provider("backup")

    def test_provider_gets_the_module(self):
        module = _vector(embedding=ONE_EMBEDDING)
        assert module._get_embedding_provider().vector is module

    def test_unlisted_name_rejected(self):
        module = _vector(store=TWO_STORES)
        with pytest.raises(KirakException) as exc_info:
            module._get_store_provider("other")
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        assert exc_info.value.status_code == 400

    def test_unconfigured_category_rejected(self):
        module = _vector(store=TWO_STORES)
        with pytest.raises(KirakException) as exc_info:
            module._get_embedding_provider()
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        # Says what to configure, not "provider 'None' is not configured".
        assert exc_info.value.message == "No vector_embedding provider is configured (vector.embedding in kirak.json)"

    def test_categories_are_independent(self):
        module = _vector(store=TWO_STORES, embedding=ONE_EMBEDDING)
        with pytest.raises(KirakException):
            module._get_store_provider("emb")


class TestRegistration:
    def test_unknown_category_rejected(self):
        with pytest.raises(ValueError, match="Unknown vector provider category 'sms'"):
            _vector().register_provider("sms", "x", _FakeStore)

    def test_wrong_base_class_rejected(self):
        with pytest.raises(TypeError, match="must subclass EmbeddingProvider"):
            _vector().register_provider("embedding", "other_store", _FakeStore)

    def test_decorator_form(self):
        module = _vector()

        @module.register_provider("embedding", "decorated")
        class _Decorated(_FakeEmbedding):
            TYPE_NAME = "decorated"

        assert module._registries["embedding"].resolve("decorated") is _Decorated

    def test_entry_point_groups(self):
        registries = _vector()._registries
        assert registries["store"].entry_point_group == "kirak.vector_store_providers"
        assert registries["embedding"].entry_point_group == "kirak.vector_embedding_providers"


class TestSecrets:
    def test_secret_read_from_category_env_var(self, monkeypatch):
        monkeypatch.setenv("KIRAK_VECTOR_STORE_PRIMARY_API_KEY", "sk-test")
        module = _vector(store=TWO_STORES)
        assert module._get_store_provider().config["api_key"] == "sk-test"
