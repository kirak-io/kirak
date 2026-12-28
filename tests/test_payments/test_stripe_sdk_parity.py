# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Our form encoder puts the same bytes on the wire as the SDK's did.

The encoder is the one part of the migration with no way to tell from the outside that it is
subtly wrong: a mis-nested key does not fail, Stripe just ignores the parameter, so a checkout
session silently loses its metadata or its product name. This pins it against the implementation
it replaces, for the payloads the provider actually sends.

Skipped when the SDK is not installed, which is the normal state: it is a dev dependency,
kept so this comparison can still be run.
"""
from urllib.parse import urlencode

import pytest

sdk_encode = pytest.importorskip("stripe._api_requestor")._api_encode

from kirak.payments.services.stripe_api import form_pairs  # noqa: E402

# Every distinct shape the provider sends, taken from the call sites in stripe.py,
# stripe_methods.py and stripe_connect.py.
PAYLOADS = {
    "checkout session, one-time": {
        "mode": "payment",
        "success_url": "https://app.example.com/payment/success?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://app.example.com/payment/cancel",
        "client_reference_id": "17",
        "customer_email": "buyer@example.com",
        "line_items": [{
            "price_data": {
                "currency": "usd",
                "unit_amount": 2999,
                "product_data": {"name": "Order 17", "description": "Two items"},
            },
            "quantity": 2,
        }],
        "metadata": {"user_id": "5", "db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0011", "kirak_ref": "abc123"},
        "payment_intent_data": {"metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0011"}},
    },
    "checkout session, subscription": {
        "mode": "subscription",
        "line_items": [{"price": "price_123", "quantity": 1}],
        "subscription_data": {"metadata": {"user_id": "5"}, "trial_period_days": 14},
        "allow_promotion_codes": True,
    },
    "checkout session, setup mode": {
        "mode": "setup",
        "customer": "cus_1",
        "currency": "usd",
        "success_url": "https://app.example.com/account",
        "cancel_url": "https://app.example.com/payment/cancel",
        "metadata": {"user_id": "5", "kirak_setup": "1", "kirak_instance": "stripe",
                     "consent_text": "Save my card for future payments"},
    },
    "refund": {"payment_intent": "pi_123", "amount": 500,
               "metadata": {"reason": "customer request"}},
    "customer create": {"metadata": {"user_id": "5"}, "email": "buyer@example.com"},
    "customer default method": {"invoice_settings": {"default_payment_method": "pm_1"}},
    "payment method attach": {"customer": "cus_1"},
    "off-session charge": {
        "amount": 1500,
        "currency": "usd",
        "customer": "cus_1",
        "payment_method": "pm_1",
        "off_session": True,
        "confirm": True,
        "description": "Monthly top-up",
        "metadata": {"db_transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0015", "user_id": "5", "kirak_off_session": "1",
                     "kirak_instance": "stripe", "kirak_ref": "abc123"},
    },
    "off-session charge, connect": {
        "amount": 1500,
        "currency": "usd",
        "customer": "cus_1",
        "payment_method": "pm_1",
        "off_session": True,
        "confirm": True,
        "application_fee_amount": 150,
        "transfer_data": {"destination": "acct_1"},
    },
    "subscription cancel at period end": {"cancel_at_period_end": True},
    "subscription update": {
        "items": [{"id": "si_1", "price": "price_456", "quantity": 3}],
        "proration_behavior": "create_prorations",
        "cancel_at_period_end": False,
    },
    "subscription pause": {"pause_collection": {"behavior": "void"}},
    "subscription resume": {"pause_collection": ""},
    "billing portal": {"customer": "cus_1", "return_url": "https://app.example.com/account"},
    "product create": {"id": "kirak_pro", "name": "Pro"},
    # A GET query, and the only payload sending a list of plain strings: lookup_keys[0]=...
    "price search by lookup key": {"lookup_keys": ["kirak_pro_month_2900"], "active": True, "limit": 1},
    "price create": {
        "product": "kirak_pro",
        "currency": "usd",
        "unit_amount": 2900,
        "recurring": {"interval": "month", "interval_count": 1},
        "lookup_key": "kirak_pro_month_2900",
        "metadata": {"kirak_plan": "pro", "duration": "monthly"},
    },
    "dispute evidence": {
        "evidence": {
            "product_description": "A subscription to the pro plan",
            "customer_email_address": "buyer@example.com",
            "uncategorized_text": "The customer used the service for 40 days",
        },
        "submit": True,
    },
    # email is passed as `email or None`, so the None case is a real one, not a hypothetical.
    "connect account create": {
        "type": "express",
        "country": "US",
        "email": None,
        "capabilities": {"card_payments": {"requested": True}, "transfers": {"requested": True}},
        "settings": {"payouts": {"schedule": {"interval": "daily"}}},
        "metadata": {"user_id": "5"},
    },
    "connect account link": {
        "account": "acct_1",
        "refresh_url": "https://app.example.com/connect/refresh",
        "return_url": "https://app.example.com/connect/return",
        "type": "account_onboarding",
    },
    "list filter": {"charge": "ch_1", "limit": 100},
    # The values that are easy to get wrong on their own.
    "edge values": {"paid": True, "live": False, "fee": 0, "missing": None,
                    "expand": ["customer", "invoice"], "note": "a+b c&d=e"},
}


def encoded(pairs) -> str:
    # Sorted because neither encoder promises an order, and urlencode because the SDK yields the
    # raw value (0, True) and leaves the stringifying to it.
    return urlencode(sorted((key, str(value)) for key, value in pairs))


@pytest.mark.parametrize("name", sorted(PAYLOADS))
def test_our_encoding_matches_the_sdks(name):
    payload = PAYLOADS[name]
    assert encoded(form_pairs(payload)) == encoded(sdk_encode(payload, "V1"))
