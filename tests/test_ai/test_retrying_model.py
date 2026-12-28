"""A provider's brief overload (5xx) is retried per request instead of ending the agent run.

Found in Kirak Studio's builder, 2026-11-20: Gemini answered 503 "high demand" on about one call
in three, and every 503 ended the run, so two of four builds never reached a plan.
"""
import asyncio

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from kirak.ai import retrying_model
from kirak.ai.retrying_model import RetryingModel, with_retries


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    async def instant(_seconds):
        return None
    monkeypatch.setattr(retrying_model.asyncio, "sleep", instant)


def _failing(statuses):
    """A model that answers each status in turn with an error, then "ok"; calls counts requests."""
    calls = []

    def answer(messages, info: AgentInfo):
        calls.append(1)
        if len(calls) <= len(statuses):
            raise ModelHTTPError(statuses[len(calls) - 1], "test-model", {"error": "overloaded"})
        return ModelResponse(parts=[TextPart("ok")])

    async def stream(messages, info: AgentInfo):
        calls.append(1)
        if len(calls) <= len(statuses):
            raise ModelHTTPError(statuses[len(calls) - 1], "test-model", {"error": "overloaded"})
        yield "ok"

    return FunctionModel(answer, stream_function=stream), calls


def test_a_503_is_retried_and_the_run_succeeds():
    model, calls = _failing([503, 503])
    result = asyncio.run(Agent(RetryingModel(model)).run("hi"))
    assert result.output == "ok"
    assert len(calls) == 3


def test_a_streamed_run_is_retried_too():
    model, calls = _failing([529])

    async def run():
        async with Agent(RetryingModel(model)).run_stream("hi") as streamed:
            return await streamed.get_output()

    assert asyncio.run(run()) == "ok"
    assert len(calls) == 2


@pytest.mark.parametrize("status", [400, 401, 429])
def test_a_client_error_is_not_retried(status):
    model, calls = _failing([status])
    with pytest.raises(ModelHTTPError):
        asyncio.run(Agent(RetryingModel(model)).run("hi"))
    assert len(calls) == 1


def test_it_gives_up_after_the_last_delay():
    model, calls = _failing([503] * 10)
    with pytest.raises(ModelHTTPError):
        asyncio.run(Agent(RetryingModel(model, delays=(1, 1))).run("hi"))
    assert len(calls) == 3


def test_the_model_is_resolved_on_first_use_and_keeps_its_name():
    wrapped = with_retries("test")
    assert isinstance(wrapped, RetryingModel) and wrapped._resolved is None
    assert wrapped.model_name == "test"
    assert with_retries(None) is None and with_retries(wrapped) is wrapped


@pytest.mark.parametrize("error_class", ["ModelRequestRejectedError", "ModelQuotaExceededError",
                                         "ModelRateLimitError", "ModelAuthenticationError"])
def test_an_error_the_provider_calls_permanent_is_not_retried(error_class):
    # pydantic-ai raises these without an HTTP status too, for example a request it refuses
    # to send; sending it again unchanged cannot succeed.
    from pydantic_ai import exceptions
    error = getattr(exceptions, error_class)
    calls = []

    def answer(messages, info: AgentInfo):
        calls.append(1)
        raise error("test-model", "refused")

    with pytest.raises(error):
        asyncio.run(Agent(RetryingModel(FunctionModel(answer))).run("hi"))
    assert len(calls) == 1


def test_a_connection_error_is_retried():
    from pydantic_ai.exceptions import ModelConnectionError
    calls = []

    def answer(messages, info: AgentInfo):
        calls.append(1)
        if len(calls) == 1:
            raise ModelConnectionError("test-model", "connection reset")
        return ModelResponse(parts=[TextPart("ok")])

    assert asyncio.run(Agent(RetryingModel(FunctionModel(answer))).run("hi")).output == "ok"
    assert len(calls) == 2
