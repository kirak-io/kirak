# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The vector module registers, lazy-loads and stays out of apps that do not enable it."""
import json
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI

import kirak  # noqa: F401 -- runs the optional-module bootstrap
from kirak.core.manifest import VectorManifest, load_manifest
from kirak.kirak_instance import Kirak
from kirak.vector import Vector


def _load(tmp_path, data=None):
    (tmp_path / "kirak.json").write_text(json.dumps({"version": "1", **(data or {})}), encoding="utf-8")
    return load_manifest(tmp_path)


@pytest.fixture(autouse=True)
def _in_project_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # kirak.json is read from the directory the app starts in


def _kirak(tmp_path, manifest=None):
    (tmp_path / "models.json").write_text("{}")
    (tmp_path / "kirak.json").write_text(json.dumps({"version": "1", **(manifest or {})}))
    return Kirak(app=FastAPI(), models_path=str(tmp_path / "models.json"))


class TestRegistration:
    def test_bootstrap_registers_the_module(self):
        Kirak.load_builtin_modules()  # an app does this when it starts
        assert "vector" in Kirak._module_registry

    def test_not_instantiated_until_accessed(self, tmp_path):
        k = _kirak(tmp_path)
        assert k.__dict__.get("_module_vector") is None

    def test_lazy_loads_once(self, tmp_path):
        k = _kirak(tmp_path)
        first = k.vector
        assert isinstance(first, Vector)
        assert k.vector is first

    def test_reads_its_manifest_section(self, tmp_path):
        k = _kirak(tmp_path, {"vector": {"store": {"default_provider": "pine"}}})
        assert k.vector._manifest_section() is k.manifest.vector
        assert k.vector._manifest_section().store == {"default_provider": "pine"}


class TestModuleIdentity:
    def test_slug_and_default_model(self):
        v = Vector()
        assert v.slug == "vector"
        assert v.model_name == "vector"

    def test_hook_shorthand_registers_on_the_module(self):
        v = Vector()

        @v.hook("before_search")
        async def _hook(payload):
            return payload

        assert v.hooks["vector"]["before_search"] == [_hook]

    def test_standalone_uses_default_manifest(self):
        assert Vector()._manifest_section() == VectorManifest()


class TestMounting:
    def test_not_mounted_when_not_enabled(self):
        fake = MagicMock()
        Kirak.mount_routers(fake, include_crud=False, modules=[])
        assert "vector" not in fake._mock_children

    def test_enabled_module_adds_no_http_endpoints(self):
        """The module is Python-only by design: its router, mounted when enabled, has no routes."""
        assert Vector().router().routes == []


class TestManifest:
    def test_absent_section_defaults_to_empty(self, tmp_path):
        m = _load(tmp_path)
        assert m.vector == VectorManifest()
        assert (m.vector.store, m.vector.embedding) == ({}, {})

    def test_both_categories_are_read(self, tmp_path):
        store = {"default_provider": "pine", "providers": {"pine": {"type": "pinecone", "region": "us-east-1"}}}
        embedding = {"default_provider": "openai", "providers": {"openai": {"type": "openai"}}}
        m = _load(tmp_path, {"vector": {"store": store, "embedding": embedding}})
        assert m.vector.store == store
        assert m.vector.embedding == embedding

    def test_unknown_key_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="kirak.json validation failed"):
            _load(tmp_path, {"vector": {"stores": {}}})

    def test_provider_without_type_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="kirak.json validation failed"):
            _load(tmp_path, {"vector": {"store": {"providers": {"pine": {"region": "us-east-1"}}}}})

    def test_invalid_provider_name_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="kirak.json validation failed"):
            _load(tmp_path, {"vector": {"embedding": {"providers": {"Open-AI": {"type": "openai"}}}}})
