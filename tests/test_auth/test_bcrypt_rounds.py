"""auth.bcrypt_rounds is raised to MIN_BCRYPT_ROUNDS when a lower cost is configured."""
import logging

import pytest

from kirak.core.manifest import MIN_BCRYPT_ROUNDS, AuthManifest


def test_default_cost_is_12():
    assert AuthManifest().bcrypt_rounds == 12


@pytest.mark.parametrize("rounds", [10, 12, 13])
def test_a_cost_at_or_above_the_minimum_is_kept(rounds):
    assert AuthManifest(bcrypt_rounds=rounds).bcrypt_rounds == rounds


@pytest.mark.parametrize("rounds", [4, 9])
def test_a_cost_below_the_minimum_is_raised_with_a_warning(rounds, caplog):
    with caplog.at_level(logging.WARNING, logger="kirak.manifest"):
        auth = AuthManifest(bcrypt_rounds=rounds)

    assert auth.bcrypt_rounds == MIN_BCRYPT_ROUNDS
    assert f"auth.bcrypt_rounds {rounds} is below {MIN_BCRYPT_ROUNDS}" in caplog.text
