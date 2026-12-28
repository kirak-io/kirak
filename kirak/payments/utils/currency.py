# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""ISO 4217 currency helpers (F1a).

Kirak's API and database use integer minor units of the transaction's
currency everywhere (see docs/modules/payments.md "Money & Amounts").
Gateways disagree about how many decimals a currency has and whether they
want major-unit decimals or minor-unit integers; these helpers convert at
the gateway edge, in both directions, without ever rounding.
"""
from decimal import Decimal, DecimalException
from typing import Dict, Union

from kirak.core.exceptions import KirakException

# Source: SIX Interbank Clearing (the ISO 4217 Maintenance Agency), "list one"
# (current currency and funds codes), https://www.six-group.com/en/products-
# services/financial-information/data-standards.html ->
# https://www.six-group.com/dam/download/financial-information/data-center/
# iso-currrency/lists/list-one.xml, fetched 2026-09-24. Includes ISO 4217
# amendments up to and including 180 (2025-09-22): XCG (Caribbean guilder,
# replaces ANG) and the withdrawal of BGN (Bulgaria adopted the euro
# 2026-01-01). Funds/precious-metal codes with no minor unit ("N.A." in the
# source: XAG, XAU, XBA, XBB, XBC, XBD, XDR, XPD, XPT, XSU, XTS, XUA, XXX)
# are excluded; every other fund code (e.g. XAD, USN, UYI) is kept as-is.
ISO_EXPONENTS: Dict[str, int] = {
    "AED": 2,
    "AFN": 2,
    "ALL": 2,
    "AMD": 2,
    "AOA": 2,
    "ARS": 2,
    "AUD": 2,
    "AWG": 2,
    "AZN": 2,
    "BAM": 2,
    "BBD": 2,
    "BDT": 2,
    "BHD": 3,
    "BIF": 0,
    "BMD": 2,
    "BND": 2,
    "BOB": 2,
    "BOV": 2,
    "BRL": 2,
    "BSD": 2,
    "BTN": 2,
    "BWP": 2,
    "BYN": 2,
    "BZD": 2,
    "CAD": 2,
    "CDF": 2,
    "CHE": 2,
    "CHF": 2,
    "CHW": 2,
    "CLF": 4,
    "CLP": 0,
    "CNY": 2,
    "COP": 2,
    "COU": 2,
    "CRC": 2,
    "CUP": 2,
    "CVE": 2,
    "CZK": 2,
    "DJF": 0,
    "DKK": 2,
    "DOP": 2,
    "DZD": 2,
    "EGP": 2,
    "ERN": 2,
    "ETB": 2,
    "EUR": 2,
    "FJD": 2,
    "FKP": 2,
    "GBP": 2,
    "GEL": 2,
    "GHS": 2,
    "GIP": 2,
    "GMD": 2,
    "GNF": 0,
    "GTQ": 2,
    "GYD": 2,
    "HKD": 2,
    "HNL": 2,
    "HTG": 2,
    "HUF": 2,
    "IDR": 2,
    "ILS": 2,
    "INR": 2,
    "IQD": 3,
    "IRR": 2,
    "ISK": 0,
    "JMD": 2,
    "JOD": 3,
    "JPY": 0,
    "KES": 2,
    "KGS": 2,
    "KHR": 2,
    "KMF": 0,
    "KPW": 2,
    "KRW": 0,
    "KWD": 3,
    "KYD": 2,
    "KZT": 2,
    "LAK": 2,
    "LBP": 2,
    "LKR": 2,
    "LRD": 2,
    "LSL": 2,
    "LYD": 3,
    "MAD": 2,
    "MDL": 2,
    "MGA": 2,
    "MKD": 2,
    "MMK": 2,
    "MNT": 2,
    "MOP": 2,
    "MRU": 2,
    "MUR": 2,
    "MVR": 2,
    "MWK": 2,
    "MXN": 2,
    "MXV": 2,
    "MYR": 2,
    "MZN": 2,
    "NAD": 2,
    "NGN": 2,
    "NIO": 2,
    "NOK": 2,
    "NPR": 2,
    "NZD": 2,
    "OMR": 3,
    "PAB": 2,
    "PEN": 2,
    "PGK": 2,
    "PHP": 2,
    "PKR": 2,
    "PLN": 2,
    "PYG": 0,
    "QAR": 2,
    "RON": 2,
    "RSD": 2,
    "RUB": 2,
    "RWF": 0,
    "SAR": 2,
    "SBD": 2,
    "SCR": 2,
    "SDG": 2,
    "SEK": 2,
    "SGD": 2,
    "SHP": 2,
    "SLE": 2,
    "SOS": 2,
    "SRD": 2,
    "SSP": 2,
    "STN": 2,
    "SVC": 2,
    "SYP": 2,
    "SZL": 2,
    "THB": 2,
    "TJS": 2,
    "TMT": 2,
    "TND": 3,
    "TOP": 2,
    "TRY": 2,
    "TTD": 2,
    "TWD": 2,
    "TZS": 2,
    "UAH": 2,
    "UGX": 0,
    "USD": 2,
    "USN": 2,
    "UYI": 0,
    "UYU": 2,
    "UYW": 4,
    "UZS": 2,
    "VED": 2,
    "VES": 2,
    "VND": 0,
    "VUV": 0,
    "WST": 2,
    "XAD": 2,
    "XAF": 0,
    "XCD": 2,
    "XCG": 2,
    "XOF": 0,
    "XPF": 0,
    "YER": 2,
    "ZAR": 2,
    "ZMW": 2,
    "ZWG": 2,
}

AmountInput = Union[int, str, Decimal]


def exponent(currency: str) -> int:
    """The number of decimal digits `currency`'s minor unit has.

    Raises KirakException(code="UNSUPPORTED_CURRENCY") for a code Kirak does
    not know, rather than silently defaulting to 2.
    """
    try:
        return ISO_EXPONENTS[currency]
    except KeyError:
        raise KirakException(
            f"Unsupported currency: {currency}",
            code="UNSUPPORTED_CURRENCY",
            status_code=400,
        )


def _gateway_exponent(currency: str, overrides: Dict[str, int]) -> int:
    if currency in overrides:
        return overrides[currency]
    return exponent(currency)


def _quantize(value: Decimal, places: int) -> Decimal:
    """Quantize `value` to `places` decimal digits, never rounding.

    Rounds with the context default and then rejects the result unless it is
    exactly equal to `value` -- equivalent to quantize(rounding=
    ROUND_UNNECESSARY), which some libmpdec builds do not support as a
    rounding mode. A value with more precision than `places` raises
    AMOUNT_NOT_REPRESENTABLE instead of being rounded away.
    """
    try:
        quantized = value.quantize(Decimal(1).scaleb(-places))
    except DecimalException:
        quantized = None
    if quantized is None or quantized != value:
        raise KirakException(
            f"Amount {value} cannot be represented with {places} decimal place(s)",
            code="AMOUNT_NOT_REPRESENTABLE",
            status_code=400,
        )
    return quantized


def to_gateway(
    amount_minor: int,
    currency: str,
    *,
    major_units: bool,
    overrides: Dict[str, int] = {},
) -> Decimal:
    """Convert Kirak's integer minor units to what the gateway expects.

    major_units=False: an integer-valued Decimal in the gateway's minor
    units (usually `amount_minor` unchanged; differs only when `overrides`
    disagrees with ISO for this currency).
    major_units=True: a Decimal in major units, quantized to the gateway's
    exponent.
    Raises AMOUNT_NOT_REPRESENTABLE when the gateway's exponent is coarser
    than ISO and precision would be lost (never rounds).
    """
    iso_exp = exponent(currency)
    gateway_exp = _gateway_exponent(currency, overrides)
    major_value = Decimal(amount_minor).scaleb(-iso_exp)

    if major_units:
        return _quantize(major_value, gateway_exp)

    minor_value = major_value.scaleb(gateway_exp)
    return _quantize(minor_value, 0)


def from_gateway(
    value: AmountInput,
    currency: str,
    *,
    major_units: bool,
    overrides: Dict[str, int] = {},
) -> int:
    """The exact inverse of to_gateway: gateway amount -> Kirak minor units.

    Accepts int, str and Decimal. Rejects float with TypeError, since a
    float cannot represent a decimal amount exactly. Raises
    AMOUNT_NOT_REPRESENTABLE when `value` has more precision than ISO minor
    units allow.
    """
    if isinstance(value, float):
        raise TypeError("from_gateway does not accept float; pass int, str or Decimal")

    iso_exp = exponent(currency)
    gateway_exp = _gateway_exponent(currency, overrides)
    decimal_value = Decimal(value)

    if major_units:
        minor_value = decimal_value.scaleb(iso_exp)
    else:
        major_value = decimal_value.scaleb(-gateway_exp)
        minor_value = major_value.scaleb(iso_exp)

    return int(_quantize(minor_value, 0))


def format_major(value: Decimal) -> str:
    """A plain decimal string for `value`, never exponent notation
    (e.g. "1.234", not "1.234E+0")."""
    return format(value, "f")
