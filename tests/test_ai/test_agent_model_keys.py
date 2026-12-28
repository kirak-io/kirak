"""validate_startup: an agent whose provider key is missing fails startup, naming the agent; no agent is built."""
from types import SimpleNamespace

import pytest

from kirak.ai.ai import AI
from kirak.ai.exceptions import AIConfigurationError
import kirak.ai.agent_loader as loader

KEY_VARS = ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for var in KEY_VARS:
        monkeypatch.delenv(var, raising=False)


def _defn(name, model):
    return SimpleNamespace(name=name, model=model)


def _startup(monkeypatch, defs):
    monkeypatch.setattr(loader, "load_agents", lambda: defs)
    ai = AI()
    ai.validate_startup()
    return ai


def test_a_google_agent_without_a_key_fails_startup_and_names_the_agent(monkeypatch):
    with pytest.raises(AIConfigurationError, match="'writer'.*google:gemini.*GOOGLE_API_KEY.*GEMINI_API_KEY"):
        _startup(monkeypatch, [_defn("writer", "google:gemini-3.5-flash")])


def test_gemini_api_key_satisfies_a_google_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    ai = _startup(monkeypatch, [_defn("writer", "google:gemini-3.5-flash")])
    assert ai._kirak_agents == {}


def test_an_openai_model_needs_its_key(monkeypatch):
    with pytest.raises(AIConfigurationError, match="OPENAI_API_KEY"):
        _startup(monkeypatch, [_defn("chat", "openai:gpt-5")])
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    _startup(monkeypatch, [_defn("chat", "openai:gpt-5")])


def test_an_unknown_or_unprefixed_model_is_not_checked(monkeypatch):
    _startup(monkeypatch, [_defn("odd", "some-provider:model-x"), _defn("bare", "gemma-4")])


def test_the_first_bad_agent_is_named_even_when_others_are_fine(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    with pytest.raises(AIConfigurationError, match="'chat'"):
        _startup(monkeypatch, [_defn("writer", "google:gemini-3.5-flash"), _defn("chat", "openai:gpt-5")])
