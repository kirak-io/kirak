# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Model Prices
============
kirak.json ai.model_prices: USD per 1M tokens for models genai-prices does not price, such as
Gemma on Amazon Bedrock's OpenAI-compatible endpoint. pydantic-ai prices each response and
checks an agent's max_budget_usd from genai-prices' data; a model it cannot find there runs
with no cost and no budget. So the configured prices are added to that data:

    every genai-prices provider   each configured model first, so a configured price wins
    a provider added last         only the configured models; it matches any request URL or
                                  provider name genai-prices does not know (bedrock-mantle...)

A model is matched by the name after the model string's "<provider>:" prefix, which is the
name the provider's response reports (openai-chat:google.gemma-4-31b -> google.gemma-4-31b).
"""
import dataclasses
from decimal import Decimal
from typing import Dict, Optional

CATCH_ALL_PROVIDER_ID = "kirak-model-prices"

_installed: Optional[Dict[str, Dict[str, float]]] = None


def install(prices: Dict[str, Dict[str, float]]) -> None:
    """Add the configured prices to genai-prices' data. Once per configuration: a second call
    with the same prices does nothing, so callers need not track it."""
    global _installed
    if not prices or prices == _installed:
        return
    from genai_prices.data import providers as listed
    from genai_prices.data_snapshot import DataSnapshot, set_custom_snapshot
    from genai_prices.types import ClauseRegex, Provider

    models = [_model_info(model, price) for model, price in prices.items()]
    providers = [dataclasses.replace(p, models=models + list(p.models)) for p in listed]
    providers.append(Provider(id=CATCH_ALL_PROVIDER_ID, name="kirak.json ai.model_prices", api_pattern=".*",
                              provider_match=ClauseRegex(regex=".*"), models=models))
    set_custom_snapshot(DataSnapshot(providers=providers, from_auto_update=False))
    _installed = dict(prices)


def model_name(model: str) -> str:
    """The name a provider reports for a model string: the part after "<provider>:"."""
    return model.split(":", 1)[1] if ":" in model else model


def is_priced(model: str, prices: Dict[str, Dict[str, float]]) -> bool:
    """Whether a run of this model gets a cost: a configured price, or genai-prices lists the
    model under any provider. For kirak validate, which cannot know the request URL."""
    name = model_name(model)
    if model in prices or any(model_name(m).lower() == name.lower() for m in prices):
        return True
    from genai_prices.data import providers as listed
    return any(provider.find_model(name) for provider in listed)


def _model_info(model: str, price: Dict[str, float]):
    from genai_prices.types import ClauseEquals, ModelInfo, ModelPrice
    name = model_name(model)
    # Cached input costs the input price unless a cache price is given: a provider that
    # reports cached tokens must not make them free.
    cache_read = price.get("cache_read", price["input"])
    return ModelInfo(id=name, match=ClauseEquals(equals=name), name=name, prices=ModelPrice(
        input_mtok=Decimal(str(price["input"])), output_mtok=Decimal(str(price["output"])),
        cache_read_mtok=Decimal(str(cache_read))))
