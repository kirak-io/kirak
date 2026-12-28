# SPDX-License-Identifier: Apache-2.0
"""A model's rate_limit block is one shape or the other, never a mix that is partly ignored."""
import pytest

from kirak.core.models_schema import validate_models_config


def _models(rate_limit):
    return {"posts": {
        "table": "posts",
        "schema": {"title": {"type": "string"}},
        "access": {"fetch": [{"role": "*"}]},
        "rate_limit": rate_limit,
    }}


@pytest.mark.parametrize("rate_limit", [
    {"max_requests": 10},
    {"max_requests": 10, "window_seconds": 30, "per": "user"},
    {"default": {"max_requests": 100}, "create": {"max_requests": 5, "per": "user"}},
    {"enabled": False},
    {"enabled": True},
    {},
])
def test_valid_shapes(rate_limit):
    ok, message = validate_models_config(_models(rate_limit))
    assert ok, message


@pytest.mark.parametrize("rate_limit,fragment", [
    ({"max_requests": 10, "create": {"max_requests": 1}}, "mixes the flat form"),
    ({"per": "user"}, "without max_requests"),
    ({"window_seconds": 30}, "without max_requests"),
    ({"create": {"per": "user"}}, "rate_limit.create needs max_requests"),
    ({"default": {"window_seconds": 60}}, "rate_limit.default needs max_requests"),
])
def test_ambiguous_shapes_are_rejected(rate_limit, fragment):
    ok, message = validate_models_config(_models(rate_limit))
    assert not ok
    assert fragment in message
    assert "posts" in message
