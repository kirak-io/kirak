# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/core/manifest.py -- kirak.json loading and schema."""

import json
import pytest
from pathlib import Path


class TestLoadManifestRequired:
    def test_raises_when_no_file(self, tmp_path):
        from kirak.core.manifest import load_manifest
        with pytest.raises(FileNotFoundError, match="kirak.json not found"):
            load_manifest(tmp_path)

    def test_raises_with_helpful_message(self, tmp_path):
        from kirak.core.manifest import load_manifest
        with pytest.raises(FileNotFoundError) as exc_info:
            load_manifest(tmp_path)
        assert "kirak new" in str(exc_info.value)

    def test_loads_valid_file(self, tmp_path):
        from kirak.core.manifest import load_manifest
        manifest_file = tmp_path / "kirak.json"
        manifest_file.write_text(json.dumps({"version": "1", "modules": []}), encoding="utf-8")
        manifest = load_manifest(tmp_path)
        assert manifest.loaded
        assert manifest.version == "1"

    def test_raises_on_invalid_json(self, tmp_path):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text("{ not valid json }", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid JSON"):
            load_manifest(tmp_path)


class TestManifestDefaults:
    def _load(self, tmp_path, data=None):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(
            json.dumps(data or {"version": "1"}), encoding="utf-8"
        )
        return load_manifest(tmp_path)

    def test_auth_defaults(self, tmp_path):
        m = self._load(tmp_path)
        assert m.auth.jwt_algorithm == "HS256"
        assert m.auth.access_token_expire_hours is None
        assert m.auth.access_token_expire_minutes is None
        assert m.auth.refresh_token_expire_days == 14

    def test_cors_defaults(self, tmp_path):
        m = self._load(tmp_path)
        assert m.cors.enabled is True
        assert m.cors.allow_credentials is True
        assert m.cors.origins == []

    def test_scheduler_defaults(self, tmp_path):
        m = self._load(tmp_path)
        assert m.scheduler.default_provider is None
        assert m.scheduler.providers == {}
        assert m.scheduler.concurrency == 4
        assert m.scheduler.max_retries == 3

    def test_ai_defaults(self, tmp_path):
        m = self._load(tmp_path)
        assert m.ai.default_model is None

    def test_payments_defaults(self, tmp_path):
        m = self._load(tmp_path)
        assert m.payments.default_provider is None
        assert m.payments.providers == {}

    def test_log_level(self, tmp_path):
        m = self._load(tmp_path, {"version": "1", "log_level": "DEBUG"})
        assert m.log_level == "DEBUG"

    def test_modules_list(self, tmp_path):
        m = self._load(tmp_path, {"version": "1", "modules": ["notifications", "ai"]})
        assert m.modules == ["notifications", "ai"]

    def test_assets_path(self, tmp_path):
        m = self._load(tmp_path, {"version": "1", "assets_path": "branding/assets"})
        assert m.assets_path == "branding/assets"

    def test_every_simple_top_level_key_is_read(self, tmp_path):
        """A key the schema accepts but _build_manifest does not copy is silently ignored."""
        from kirak.core.manifest import KirakManifest
        from kirak.schemas import load_schema
        samples = {"string": "x-sample", "integer": 7, "number": 7.5, "boolean": True}
        fields = set(KirakManifest.__dataclass_fields__)
        for key, node in load_schema("manifest")["properties"].items():
            types = node.get("type")
            types = types if isinstance(types, list) else [types]
            sample_type = next((t for t in types if t in samples), None)
            if key not in fields or sample_type is None or "enum" in node:
                continue
            sample = "1.2.3" if key == "kirak_version" else samples[sample_type]  # must match its pattern
            m = self._load(tmp_path, {"version": "1", key: sample})
            assert getattr(m, key) == sample, key


class TestCorsOrigins:
    def _load(self, tmp_path, data):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(json.dumps(data), encoding="utf-8")
        return load_manifest(tmp_path)

    def test_origins_default_to_empty(self, tmp_path):
        assert self._load(tmp_path, {"version": "1"}).cors.origins == []

    def test_origins_read_from_kirak_json(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KIRAK_CORS_ORIGINS", "http://ignored.example.com")
        m = self._load(tmp_path, {"version": "1", "cors": {"origins": ["http://localhost:3000", "https://app.example.com"]}})
        assert m.cors.origins == ["http://localhost:3000", "https://app.example.com"]

    def test_duplicate_origins_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            self._load(tmp_path, {"version": "1", "cors": {"origins": ["http://a", "http://a"]}})


class TestRateLimitManifest:
    def _load(self, tmp_path, data):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(json.dumps(data), encoding="utf-8")
        return load_manifest(tmp_path)

    def test_disabled_loads_with_a_warning(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="kirak.manifest"):
            manifest = self._load(tmp_path, {"version": "1", "rate_limit": {"enabled": False}})
        assert not manifest.rate_limit.enabled
        assert "rate_limit.enabled is false" in caplog.text

    def test_enabled_loads_without_warning(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="kirak.manifest"):
            self._load(tmp_path, {"version": "1", "rate_limit": {"enabled": True}})
        assert "rate_limit" not in caplog.text


class TestCorsAllowOriginRegex:
    def test_parses_allow_origin_regex(self, tmp_path):
        from kirak.core.manifest import load_manifest
        data = {"version": "1", "cors": {"enabled": True,
                "allow_origin_regex": r"https://.*\.myapp\.kirak\.dev"}}
        (tmp_path / "kirak.json").write_text(json.dumps(data), encoding="utf-8")
        m = load_manifest(tmp_path)
        assert m.cors.allow_origin_regex == r"https://.*\.myapp\.kirak\.dev"

    def test_allow_origin_regex_defaults_none(self, tmp_path):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(
            json.dumps({"version": "1", "cors": {"enabled": True}}), encoding="utf-8"
        )
        m = load_manifest(tmp_path)
        assert m.cors.allow_origin_regex is None

    def test_apply_cors_passes_regex_to_middleware(self, tmp_path, monkeypatch):
        from fastapi import FastAPI
        from kirak.kirak_instance import _apply_cors, _load_early_manifest
        data = {"version": "1", "cors": {"enabled": True,
                "allow_origin_regex": r"https://.*\.kirak\.dev"}}
        (tmp_path / "kirak.json").write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        app = FastAPI()
        _apply_cors(app, _load_early_manifest(), True)
        cors_mw = [m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
        assert cors_mw, "CORSMiddleware was not added"
        kwargs = getattr(cors_mw[0], "kwargs", None) or getattr(cors_mw[0], "options", {})
        assert kwargs.get("allow_origin_regex") == r"https://.*\.kirak\.dev"
