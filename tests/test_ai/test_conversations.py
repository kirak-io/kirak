# SPDX-License-Identifier: Apache-2.0
"""Conversation sessions and the compaction strategy per model family."""

import json
import pytest


# ---------------------------------------------------------------------------
# Mock storage
# ---------------------------------------------------------------------------

class MockStorage:
    def __init__(self):
        self._data = {}

    async def get(self, key):
        return self._data.get(key)

    async def set(self, key, value, ex=None):
        self._data[key] = value

    async def mget(self, keys):
        return [self._data.get(k) for k in keys]

    async def scan_iter(self, match=None, count=100):
        import fnmatch
        for key in list(self._data.keys()):
            if match is None or fnmatch.fnmatch(key, match):
                yield key


# ---------------------------------------------------------------------------
# Conversation sessions
# ---------------------------------------------------------------------------

class TestSessions:
    def test_load_history_missing_returns_none(self):
        import asyncio
        from kirak.ai.sessions import ConversationStore
        store = ConversationStore({"user_id": 1, "role": "user"}, redis=MockStorage())
        result = asyncio.run(store.load("nonexistent-conv"))
        assert result is None

    def test_save_and_load_roundtrip(self):
        import asyncio
        from pydantic_ai.messages import ModelRequest, UserPromptPart
        from kirak.ai.sessions import ConversationStore, CONVERSATION_TTL_SECONDS

        store = ConversationStore({"user_id": 1, "role": "user"}, redis=MockStorage())
        messages = [ModelRequest(parts=[UserPromptPart(content="hello")])]

        async def run():
            await store.save("conv-1", messages, CONVERSATION_TTL_SECONDS)
            return await store.load("conv-1")

        result = asyncio.run(run())
        assert result is not None
        assert len(result) == 1

    def test_save_uses_correct_key(self):
        import asyncio
        from pydantic_ai.messages import ModelRequest, UserPromptPart
        from kirak.ai.sessions import ConversationStore, CONVERSATION_TTL_SECONDS

        redis = MockStorage()
        store = ConversationStore({"user_id": 1, "role": "user"}, redis=redis)
        messages = [ModelRequest(parts=[UserPromptPart(content="test")])]

        asyncio.run(store.save("conv-abc", messages, CONVERSATION_TTL_SECONDS))
        assert "kirak:ai:conv:conv-abc" in redis._data

    def test_default_ttl_is_3600(self):
        from kirak.ai.sessions import CONVERSATION_TTL_SECONDS
        assert CONVERSATION_TTL_SECONDS == 3600


# ---------------------------------------------------------------------------
# Compaction strategy
# ---------------------------------------------------------------------------

class TestCompaction:
    def _patch_anthropic(self, monkeypatch):
        import sys, types
        class FakeAnthropicCompaction:
            def __init__(self, *, token_threshold=150_000, **kwargs):
                self.token_threshold = token_threshold
        mod = types.ModuleType("pydantic_ai.models.anthropic")
        mod.AnthropicCompaction = FakeAnthropicCompaction
        monkeypatch.setitem(sys.modules, "pydantic_ai.models.anthropic", mod)
        return FakeAnthropicCompaction

    def _patch_openai(self, monkeypatch):
        import sys, types
        class FakeOpenAICompaction:
            def __init__(self, *, token_threshold=None, **kwargs):
                self.token_threshold = token_threshold
        mod = types.ModuleType("pydantic_ai.models.openai")
        mod.OpenAICompaction = FakeOpenAICompaction
        monkeypatch.setitem(sys.modules, "pydantic_ai.models.openai", mod)
        return FakeOpenAICompaction

    def test_anthropic_model_returns_anthropic_compaction(self, monkeypatch):
        from kirak.ai.agent_loop import _build_compaction
        cls = self._patch_anthropic(monkeypatch)
        result = _build_compaction("anthropic:claude-haiku-4-5-20251001")
        assert isinstance(result, cls)

    def test_anthropic_compaction_passes_threshold(self, monkeypatch):
        from kirak.ai.agent_loop import _build_compaction
        cls = self._patch_anthropic(monkeypatch)
        result = _build_compaction("anthropic:claude-haiku-4-5-20251001", token_threshold=100_000)
        assert result.token_threshold == 100_000

    def test_openai_model_returns_openai_compaction(self, monkeypatch):
        from kirak.ai.agent_loop import _build_compaction
        cls = self._patch_openai(monkeypatch)
        assert isinstance(_build_compaction("openai:gpt-4o"), cls)

    def test_openai_responses_model_returns_openai_compaction(self, monkeypatch):
        from kirak.ai.agent_loop import _build_compaction
        cls = self._patch_openai(monkeypatch)
        assert isinstance(_build_compaction("openai-responses:gpt-4o"), cls)

    def test_installed_native_compactions_are_built(self):
        # The builder returns None on ImportError, so a rename upstream would turn native
        # compaction off without an error. Check against the installed pydantic-ai, unpatched.
        from kirak.ai.agent_loop import _build_compaction
        from pydantic_ai.models.anthropic import AnthropicCompaction
        from pydantic_ai.models.openai import OpenAICompaction
        assert isinstance(_build_compaction("anthropic:claude-haiku-4-5", 1000), AnthropicCompaction)
        assert isinstance(_build_compaction("openai:gpt-4o", 1000), OpenAICompaction)

    def test_non_native_provider_returns_tiered_compaction(self):
        from kirak.ai.agent_loop import _build_compaction
        from pydantic_ai_harness.compaction import TieredCompaction
        result = _build_compaction("google:gemini-2.0-flash")
        assert isinstance(result, TieredCompaction)
        assert result.target_tokens == 150_000

    def test_non_native_provider_custom_threshold(self):
        from kirak.ai.agent_loop import _build_compaction
        from pydantic_ai_harness.compaction import TieredCompaction
        result = _build_compaction("google:gemini-2.0-flash", token_threshold=80_000)
        assert isinstance(result, TieredCompaction)
        assert result.target_tokens == 80_000

    def test_tiered_sliding_window_keeps_under_the_threshold(self):
        # The sliding-window tier must trim by tokens. Without keep_tokens it falls
        # back to keep_messages=40 and never trims a short conversation, so input tokens
        # grow unbounded past the threshold. keep_tokens is a floor on what the tier keeps,
        # so it must sit below the threshold or the trimmed history never fits it.
        from kirak.ai.agent_loop import _build_compaction
        from pydantic_ai_harness.compaction import ClearToolResults, SlidingWindowCompaction
        result = _build_compaction("google:gemini-2.0-flash", token_threshold=2000)
        clear, window = result.tiers
        assert isinstance(clear, ClearToolResults)
        assert isinstance(window, SlidingWindowCompaction)
        assert 0 < window.keep_tokens < 2000

    async def test_tiered_compaction_bounds_input_tokens(self):
        # End-to-end: over a multi-turn conversation past the threshold, the history sent
        # to the model stops growing. The
        # isinstance/target_tokens unit tests above do not check that.
        from pydantic_ai import Agent
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ModelResponse, TextPart
        from pydantic_ai.usage import RequestUsage
        from pydantic_ai_harness.compaction._shared import estimate_token_count
        from kirak.ai.agent_loop import _build_compaction

        big = "the quick brown fox jumps over the lazy dog " * 45  # ~500 heuristic tokens

        def fn(messages, info):
            # A provider counts the whole history it was sent; mirror that with the
            # harness's own heuristic so the trigger and the trim agree.
            approx = estimate_token_count(list(messages))
            return ModelResponse(
                parts=[TextPart(content="A " + big)],
                usage=RequestUsage(input_tokens=approx, output_tokens=200),
                model_name="function",
            )

        agent = Agent(FunctionModel(fn), capabilities=[_build_compaction("google:x", 2000)])
        history = None
        seen = []
        for _ in range(8):
            res = await agent.run("Q " + big, message_history=history)
            history = res.all_messages()
            seen.append(res.usage.input_tokens)
        # Crosses the threshold on turn 3, then plateaus under it instead of growing.
        assert seen[-1] < seen[2] + 1000, seen
        assert max(seen[3:]) < 2000, seen

    def test_none_threshold_disables_compaction(self):
        from kirak.ai.agent_loop import _build_compaction
        assert _build_compaction("anthropic:claude-haiku-4-5-20251001", None) is None
        assert _build_compaction("openai:gpt-4o", None) is None
        assert _build_compaction("google:gemini-2.0-flash", None) is None

    def test_anthropic_returns_none_when_unavailable(self, monkeypatch):
        import sys
        from kirak.ai.agent_loop import _build_compaction
        monkeypatch.setitem(sys.modules, "pydantic_ai.models.anthropic", None)
        assert _build_compaction("anthropic:claude-haiku-4-5-20251001") is None

    def test_openai_returns_none_when_unavailable(self, monkeypatch):
        import sys
        from kirak.ai.agent_loop import _build_compaction
        monkeypatch.setitem(sys.modules, "pydantic_ai.models.openai", None)
        assert _build_compaction("openai:gpt-4o") is None
