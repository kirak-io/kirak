# SPDX-License-Identifier: Apache-2.0
"""kirak.ai.prompt and run_agent send files from the app's storage to the model.

Before, both took text only, so an app could pass a photo's URL inside the prompt, which the
model cannot open. A file is named by its storage path, read as the caller (so a user cannot have
the model read another user's file), checked against the model's inputs, and sent after the text.
"""
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import BinaryContent, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from kirak.ai import attachments as attachments_module
from kirak.core.exceptions import KirakException, NotFoundError, ValidationError
from tests.test_ai.test_ai import _collect_sse, make_ai_with_agent

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
PDF = b"%PDF-1.7\n" + b"\x00" * 32
USER = {"role": "user", "user_id": "u7", "id": "u7"}


class _Provider:
    """A storage provider holding files by key; records the keys read."""
    instance_name = "main"

    def __init__(self, files):
        self.files = files
        self.read_keys = []

    async def read(self, key, max_bytes):
        self.read_keys.append(key)
        return self.files.get(key)


class _Storage:
    """Stands in for kirak.storage: one provider."""
    logger = None

    def __init__(self, files):
        self.provider = _Provider(files)
        self.calls = self.provider.read_keys

    def _get_provider(self, name=None):
        return self.provider


def _sent_parts(seen):
    """The user prompt's content items the model received."""
    prompt = next(p for m in seen for p in m.parts if isinstance(p, UserPromptPart))
    return prompt.content if isinstance(prompt.content, list) else [prompt.content]


def _capturing_model(seen):
    def answer(messages, info):
        seen.extend(messages)
        return ModelResponse(parts=[TextPart("a blue shirt")])

    async def stream(messages, info):
        seen.extend(messages)
        yield "a blue shirt"

    return FunctionModel(answer, stream_function=stream)


def _agent_ai(files):
    ai = make_ai_with_agent()
    storage = _Storage(files)
    ai._kirak_instance = SimpleNamespace(storage=storage)
    return ai, storage


async def test_run_agent_sends_the_file_after_the_text_and_reads_it_as_the_caller():
    ai, storage = _agent_ai({"u7/shirt.png": PNG})
    seen = []
    with ai._kirak_agents["test-agent"]._agent.override(model=_capturing_model(seen)):
        result = await _run_as(ai, USER, {
            "agent": "test-agent", "prompt": "What is this?", "attachments": [{"path": "shirt.png"}]})
    assert result["data"]["output"] == "a blue shirt"
    text, image = _sent_parts(seen)
    assert text == "What is this?"
    assert isinstance(image, BinaryContent) and image.data == PNG and image.media_type == "image/png"
    assert storage.calls == ["u7/shirt.png"]  # the caller's own folder: read as the caller, never as system


async def _run_as(ai, user, params):
    from kirak.ai.ai import _run_agent
    return await _run_agent(ai, ai.model_name, params, user)


async def test_a_streamed_run_sends_the_file_too():
    from kirak.ai.router import _run_agent_stream
    ai, _ = _agent_ai({"u7/bill.pdf": PDF})
    seen = []
    with ai._kirak_agents["test-agent"]._agent.override(model=_capturing_model(seen)):
        events = await _collect_sse(_run_agent_stream(ai, {
            "agent": "test-agent", "prompt": "Total?", "attachments": [{"path": "bill.pdf"}]}, USER))
    assert events[-1]["type"] == "done"
    text, document = _sent_parts(seen)
    assert text == "Total?" and document.media_type == "application/pdf" and document.data == PDF


async def test_prompt_sends_the_file(monkeypatch):
    from kirak.ai import retrying_model
    from kirak.ai.ai import AI, _prompt
    seen = []
    monkeypatch.setattr(retrying_model, "with_retries", lambda model: _capturing_model(seen))
    ai = AI()
    storage = _Storage({"u7/shirt.png": PNG})
    ai._kirak_instance = SimpleNamespace(storage=storage)
    result = await _prompt(ai, ai.model_name, {"prompt": "Describe it.", "model": "test",
                                               "attachments": [{"path": "shirt.png"}]}, USER)
    assert result["data"]["output"] == "a blue shirt"
    assert [type(p).__name__ for p in _sent_parts(seen)] == ["str", "BinaryContent"]


@pytest.mark.parametrize("attachments, message", [
    ("shirt.png", "list"),
    ([{"url": "https://example.com/a.png"}], "path"),
    ([{"path": ""}], "path"),
    ([{"path": "notes.docx"}], "file type"),
    ([{"path": f"p{i}.png"} for i in range(11)], "at most 10"),
])
async def test_bad_attachments_are_refused_before_any_read(attachments, message):
    ai, storage = _agent_ai({})
    with pytest.raises(ValidationError, match=message):
        await _run_as(ai, USER, {"agent": "test-agent", "prompt": "hi", "attachments": attachments})
    assert storage.calls == []


async def test_a_model_that_cannot_read_images_is_refused_before_any_read(monkeypatch):
    monkeypatch.setattr(attachments_module, "_model_profile", lambda model: {"supports_image_input": False})
    ai, storage = _agent_ai({"u7/shirt.png": PNG})
    with pytest.raises(ValidationError, match="cannot read image/png"):
        await _run_as(ai, USER, {"agent": "test-agent", "prompt": "hi", "attachments": [{"path": "shirt.png"}]})
    assert storage.calls == []


async def test_a_missing_file_is_not_found():
    ai, _ = _agent_ai({})
    with pytest.raises(NotFoundError):
        await _run_as(ai, USER, {"agent": "test-agent", "prompt": "hi", "attachments": [{"path": "gone.png"}]})


async def test_attachments_need_the_storage_module():
    ai = make_ai_with_agent()
    ai._kirak_instance = SimpleNamespace()
    with pytest.raises(KirakException, match="storage module"):
        await _run_as(ai, USER, {"agent": "test-agent", "prompt": "hi", "attachments": [{"path": "a.png"}]})


async def test_attachments_are_not_passed_to_tools_as_context():
    from kirak.ai.ai import _OWN_KEYS
    assert "attachments" in _OWN_KEYS
