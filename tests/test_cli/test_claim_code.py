# SPDX-License-Identifier: Apache-2.0
from collections import Counter

import pytest

from kirak.cli.deploy.claim import (
    ALPHABET,
    generate_claim_code,
    hash_claim_code,
    normalize_claim_code,
    validate_claim_code_format,
)


def test_generate_matches_format():
    assert validate_claim_code_format(generate_claim_code())


def test_generated_chars_in_alphabet():
    code = generate_claim_code()
    for ch in code.replace("-", ""):
        assert ch in ALPHABET


def test_validate_returns_true_for_valid():
    assert validate_claim_code_format("K7QM-3XRD")


def test_validate_returns_false_for_zero():
    assert not validate_claim_code_format("K0QM-3XRD")


def test_validate_returns_false_for_one():
    assert not validate_claim_code_format("K1QM-3XRD")


def test_validate_returns_false_for_capital_O():
    assert not validate_claim_code_format("KOQM-3XRD")


def test_validate_returns_false_for_capital_I():
    assert not validate_claim_code_format("KIQM-3XRD")


def test_validate_returns_false_no_hyphen():
    assert not validate_claim_code_format("K7QM3XRD")


def test_validate_returns_false_wrong_length():
    assert not validate_claim_code_format("K7QM-3XR")


def test_validate_returns_false_empty():
    assert not validate_claim_code_format("")


def test_hash_returns_64_char_hex():
    h = hash_claim_code("K7QM-3XRD")
    assert len(h) == 64
    assert all(c in "0123456789abcdef" for c in h)


def test_hash_is_deterministic():
    assert hash_claim_code("K7QM-3XRD") == hash_claim_code("K7QM-3XRD")


def test_normalize_strips_hyphen():
    assert normalize_claim_code("K7QM-3XRD") == "K7QM3XRD"


def test_normalize_strips_whitespace_and_lowercases():
    assert normalize_claim_code("k7qm 3xrd") == "K7QM3XRD"


def test_normalize_raises_on_invalid_char():
    with pytest.raises(ValueError):
        normalize_claim_code("K0QM-3XRD")


def test_normalize_raises_on_wrong_length():
    with pytest.raises(ValueError):
        normalize_claim_code("K7QM")


def test_entropy_distribution():
    counts: Counter = Counter()
    for _ in range(10_000):
        for ch in generate_claim_code().replace("-", ""):
            counts[ch] += 1
    total = sum(counts.values())
    for ch in ALPHABET:
        assert ch in counts, f"Character {ch!r} never appeared in 10,000 codes"
        assert counts[ch] / total < 0.10, f"Character {ch!r} over-represented"
