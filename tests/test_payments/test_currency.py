# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""ISO 4217 currency helpers (F1a): the exponent table, and the exact
conversion between Kirak's minor-unit integers and a gateway's amount
representation."""
from decimal import Decimal

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.utils.currency import (
    ISO_EXPONENTS,
    exponent,
    format_major,
    from_gateway,
    to_gateway,
)


def test_table_has_expected_exponents():
    assert ISO_EXPONENTS["USD"] == 2
    assert ISO_EXPONENTS["JPY"] == 0
    assert ISO_EXPONENTS["KRW"] == 0
    assert ISO_EXPONENTS["CLP"] == 0
    assert ISO_EXPONENTS["ISK"] == 0
    assert ISO_EXPONENTS["KWD"] == 3
    assert ISO_EXPONENTS["BHD"] == 3
    assert ISO_EXPONENTS["OMR"] == 3
    assert ISO_EXPONENTS["JOD"] == 3
    assert ISO_EXPONENTS["TND"] == 3
    assert ISO_EXPONENTS["CLF"] == 4


def test_every_code_is_three_upper_letters_and_known_exponent():
    assert len(ISO_EXPONENTS) > 150
    for code, exp in ISO_EXPONENTS.items():
        assert len(code) == 3
        assert code == code.upper()
        assert code.isalpha()
        assert exp in (0, 2, 3, 4)


def test_unknown_currency_rejected():
    with pytest.raises(KirakException) as ei:
        exponent("ZZZ")
    assert ei.value.code == "UNSUPPORTED_CURRENCY"
    assert ei.value.status_code == 400


# The conversion depends on the currency only through its exponent: one code per exponent.
@pytest.mark.parametrize("code", ["JPY", "USD", "KWD", "CLF"])
@pytest.mark.parametrize("value", [0, 1, 12345])
@pytest.mark.parametrize("major_units", [False, True])
def test_round_trip_every_exponent(code, value, major_units):
    gateway_value = to_gateway(value, code, major_units=major_units)
    result = from_gateway(gateway_value, code, major_units=major_units)
    assert result == value


def test_major_units_decimal():
    assert format_major(to_gateway(1050, "USD", major_units=True)) == "10.50"
    assert format_major(to_gateway(1000, "JPY", major_units=True)) == "1000"
    assert format_major(to_gateway(1234, "KWD", major_units=True)) == "1.234"


def test_not_representable_rejected():
    with pytest.raises(KirakException) as ei:
        to_gateway(150050, "IDR", major_units=False, overrides={"IDR": 0})
    assert ei.value.code == "AMOUNT_NOT_REPRESENTABLE"
    assert ei.value.status_code == 400

    result = to_gateway(150000, "IDR", major_units=False, overrides={"IDR": 0})
    assert result == Decimal("1500")


def test_override_to_more_decimals():
    # Stripe treats ISK (ISO exponent 0) as a 2-decimal currency.
    minor = to_gateway(500, "ISK", major_units=False, overrides={"ISK": 2})
    assert minor == Decimal("50000")

    back = from_gateway(minor, "ISK", major_units=False, overrides={"ISK": 2})
    assert back == 500


def test_float_rejected():
    with pytest.raises(TypeError):
        from_gateway(10.5, "USD", major_units=True)


def test_from_gateway_extra_precision_rejected():
    with pytest.raises(KirakException) as ei:
        from_gateway("10.505", "USD", major_units=True)
    assert ei.value.code == "AMOUNT_NOT_REPRESENTABLE"
    assert ei.value.status_code == 400
