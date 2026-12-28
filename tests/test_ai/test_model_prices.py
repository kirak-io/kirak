# SPDX-License-Identifier: Apache-2.0
"""kirak.json ai.model_prices: models genai-prices does not price get a cost and a budget."""
from decimal import Decimal

import pytest
from genai_prices.data_snapshot import set_custom_snapshot
from pydantic_ai import Agent
from pydantic_ai._genai_prices import best_effort_price
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RequestUsage, UsageLimits

from kirak.ai import model_prices

MANTLE = "https://bedrock-mantle.us-east-1.api.aws/openai/v1/"
GEMMA = {"openai-chat:google.gemma-4-31b": {"input": 0.14, "output": 0.40}}
MTOK = RequestUsage(input_tokens=1_000_000, output_tokens=1_000_000)


@pytest.fixture(autouse=True)
def bundled_prices():
    # The prices are process-wide: every test starts from, and leaves, genai-prices' own data.
    set_custom_snapshot(None)
    model_prices._installed = None
    yield
    set_custom_snapshot(None)
    model_prices._installed = None


def _gemma_price():
    return best_effort_price(MTOK, model_name="google.gemma-4-31b", provider_api_url=MANTLE, provider_name="openai")


def test_a_model_genai_prices_does_not_list_is_priced_from_the_config():
    # Gemma on Bedrock's OpenAI-compatible endpoint: no provider has that URL or that model.
    assert _gemma_price() is None
    model_prices.install(GEMMA)
    assert _gemma_price().total_price == Decimal("0.54")


def test_cached_input_costs_the_input_price_unless_a_cache_price_is_given():
    cached = RequestUsage(input_tokens=1_000_000, cache_read_tokens=400_000)
    model_prices.install(GEMMA)
    price = best_effort_price(cached, model_name="google.gemma-4-31b", provider_api_url=MANTLE, provider_name="openai")
    assert price.total_price == Decimal("0.14")
    model_prices.install({"openai-chat:google.gemma-4-31b": {"input": 0.14, "output": 0.40, "cache_read": 0.0}})
    price = best_effort_price(cached, model_name="google.gemma-4-31b", provider_api_url=MANTLE, provider_name="openai")
    assert price.total_price == Decimal("0.084")


def test_a_configured_price_wins_over_genai_prices_and_others_are_unchanged():
    listed = best_effort_price(MTOK, model_name="gemini-3.5-flash-lite", provider_name="google-gla").total_price
    model_prices.install({**GEMMA, "google:gemini-3.5-flash-lite": {"input": 1, "output": 1}})
    assert best_effort_price(MTOK, model_name="gemini-3.5-flash-lite", provider_name="google-gla").total_price == 2
    assert best_effort_price(MTOK, model_name="gpt-4o", provider_name="openai").total_price > 0
    assert best_effort_price(MTOK, model_name="no-such-model", provider_api_url=MANTLE, provider_name="openai") is None
    assert listed != 2


async def test_max_budget_usd_stops_a_run_of_a_configured_model():
    # TestModel has no genai-prices entry: without a price the cost limit is never checked.
    limits = UsageLimits(cost_limit=Decimal("0.001"))
    result = await Agent(TestModel()).run("hi", usage_limits=limits)
    assert result.usage.cost is None
    model_prices.install({"test:test": {"input": 1000, "output": 1000}})
    with pytest.raises(UsageLimitExceeded):
        await Agent(TestModel()).run("hi", usage_limits=limits)


def test_install_is_a_no_op_for_no_prices_and_for_the_same_prices():
    model_prices.install({})
    assert model_prices._installed is None
    model_prices.install(GEMMA)
    first = model_prices._installed
    model_prices.install(dict(GEMMA))
    assert model_prices._installed is first


def test_the_ai_module_installs_the_configured_prices_when_it_builds_agents():
    from kirak.ai.ai import AI
    from kirak.core.manifest import AIManifest

    ai = AI()
    ai._config = AIManifest(model_prices=GEMMA)
    ai._agent_definitions = {}
    ai._load_agents()
    assert _gemma_price().total_price == Decimal("0.54")


@pytest.mark.parametrize("model, prices, priced", [
    ("openai-chat:google.gemma-4-31b", {}, False),
    ("openai-chat:google.gemma-4-31b", GEMMA, True),
    ("google:gemini-3.5-flash", {}, True),
])
def test_is_priced(model, prices, priced):
    assert model_prices.is_priced(model, prices) is priced
