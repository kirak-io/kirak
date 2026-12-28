# SPDX-License-Identifier: Apache-2.0
"""A provider's access token must not reach kirak.log or the monitoring log table.

Some provider APIs take the token in the URL query. When that call fails, `requests` puts the
whole URL in the exception message, and Kirak logs the exception.
"""
import pytest

TOKEN = "eyJraWQiOiJhdXRo.SECRET-ACCESS-TOKEN-VALUE"
URL = f"https://api.example.com/2.0/user/emails?access_token={TOKEN}"


class TestRedact:
    @pytest.mark.parametrize("name", ["access_token", "refresh_token", "id_token", "token", "code",
                                      "client_secret", "api_key", "appsecret_proof"])
    def test_a_sensitive_query_value_is_replaced(self, name):
        from kirak.core.base_module import _redact

        out = _redact(f"HTTPError 401 for url: https://x.example/p?{name}={TOKEN}")
        assert TOKEN not in out
        assert f"?{name}=[REDACTED]" in out

    def test_other_query_values_and_later_parameters_are_kept(self):
        from kirak.core.base_module import _redact

        out = _redact(f"https://x.example/p?page=2&access_token={TOKEN}&limit=5")
        assert out == "https://x.example/p?page=2&access_token=[REDACTED]&limit=5"

    def test_a_bearer_token_is_replaced(self):
        from kirak.core.base_module import _redact

        out = _redact(f"sent header Authorization: Bearer {TOKEN}")
        assert TOKEN not in out
        assert "Bearer [REDACTED]" in out

    @pytest.mark.parametrize("text", [
        "[SOCIAL_CALLBACK] github pipeline error: no email in details",
        "KirakException code=INTERNAL_ERROR status=500",
        "request to https://x.example/p?page=2 took 3 ms",
    ])
    def test_ordinary_text_is_unchanged(self, text):
        from kirak.core.base_module import _redact

        assert _redact(text) == text


class TestLoggedRecords:
    @pytest.fixture(autouse=True)
    def _reset_shared_handler(self):
        import kirak.core.base_module as base_module_mod

        base_module_mod._shared_file_handler = None
        yield
        if base_module_mod._shared_file_handler is not None:
            base_module_mod._shared_file_handler.close()
        base_module_mod._shared_file_handler = None
        base_module_mod.set_log_sink(None)

    def _module(self, tmp_path, monkeypatch):
        import kirak.core.base_module as base_module_mod
        from kirak.core.base_module import BaseModule

        monkeypatch.setattr(base_module_mod, "_log_dir", str(tmp_path))
        return BaseModule(slug="test-redaction")

    def _fail(self):
        try:
            raise RuntimeError(f"401 Client Error: Unauthorized for url: {URL}")
        except RuntimeError as exc:
            return exc

    def test_the_log_file_never_holds_the_token(self, tmp_path, monkeypatch):
        from kirak.core.base_module import DEFAULT_LOG_FILENAME

        module = self._module(tmp_path, monkeypatch)
        exc = self._fail()
        module.logger.error(f"[SOCIAL_CALLBACK] bitbucket pipeline error: {exc}", exc_info=exc)
        for handler in module.logger.handlers:
            handler.flush()

        content = (tmp_path / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        assert TOKEN not in content
        assert "access_token=[REDACTED]" in content
        assert "Traceback" in content and "RuntimeError" in content

    def test_the_traceback_alone_is_redacted(self, tmp_path, monkeypatch):
        from kirak.core.base_module import DEFAULT_LOG_FILENAME

        module = self._module(tmp_path, monkeypatch)
        module.logger.error("pipeline error", exc_info=self._fail())
        for handler in module.logger.handlers:
            handler.flush()

        content = (tmp_path / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        assert TOKEN not in content
        assert "access_token=[REDACTED]" in content

    def test_the_monitoring_sink_gets_the_redacted_message(self, tmp_path, monkeypatch):
        import kirak.core.base_module as base_module_mod

        module = self._module(tmp_path, monkeypatch)
        seen = []
        base_module_mod.set_log_sink(lambda record: seen.append(record.getMessage()))
        module.logger.error(f"pipeline error: {self._fail()}")

        assert len(seen) == 1
        assert TOKEN not in seen[0]
        assert "access_token=[REDACTED]" in seen[0]

    def test_a_message_with_arguments_is_redacted(self, tmp_path, monkeypatch):
        from kirak.core.base_module import DEFAULT_LOG_FILENAME

        module = self._module(tmp_path, monkeypatch)
        module.logger.error("call failed: %s", URL)
        for handler in module.logger.handlers:
            handler.flush()

        content = (tmp_path / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        assert TOKEN not in content
