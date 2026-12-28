# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Every provider refuses a call that leaves out a parameter it needs, with a 400 and a
code naming the parameter, before it reaches the gateway."""
import pytest

from kirak.core.exceptions import KirakException
from tests.test_payments import (
    test_airwallex as airwallex,
    test_flutterwave_payments as flutterwave_payments,
    test_flutterwave_subscriptions as flutterwave_subscriptions,
    test_mercadopago as mercadopago,
    test_omise as omise,
    test_paddle_payments as paddle_payments,
    test_paddle_subscriptions as paddle_subscriptions,
    test_paypal_payments as paypal_payments,
    test_paystack_payments as paystack_payments,
    test_paystack_subscriptions as paystack_subscriptions,
    test_razorpay_provider as razorpay,
    test_square_provider as square,
    test_stripe_connect as stripe_connect,
    test_stripe_provider as stripe,
    test_telr as telr,
    test_xendit as xendit,
)
from tests.test_payments.conftest import FakeCrud


def _with_crud(module):
    return lambda: module._provider(FakeCrud())


AIRWALLEX = _with_crud(airwallex)
FLUTTERWAVE = _with_crud(flutterwave_payments)
FLUTTERWAVE_SUBSCRIPTIONS = _with_crud(flutterwave_subscriptions)
MERCADOPAGO = _with_crud(mercadopago)
OMISE = _with_crud(omise)
PADDLE = _with_crud(paddle_payments)
PADDLE_SUBSCRIPTIONS = _with_crud(paddle_subscriptions)
PAYPAL = _with_crud(paypal_payments)
PAYSTACK = _with_crud(paystack_payments)
PAYSTACK_SUBSCRIPTIONS = _with_crud(paystack_subscriptions)
RAZORPAY = razorpay._make_provider
SQUARE = square._make_provider
STRIPE = stripe._make_provider
STRIPE_CONNECT = stripe_connect._connect_provider
TELR = _with_crud(telr)
XENDIT = _with_crud(xendit)

PAYMENT_ID = "MISSING_PAYMENT_ID"
SUBSCRIPTION_ID = "MISSING_SUBSCRIPTION_ID"
NEW_PLAN_ID = "MISSING_NEW_PLAN_ID"
DISPUTE_ID = "MISSING_DISPUTE_ID"
USER_ID = "MISSING_USER_ID"

CASES = {
    "airwallex-verify": (AIRWALLEX, "verify_payment", {}, PAYMENT_ID),
    "airwallex-refund": (AIRWALLEX, "refund_payment", {}, PAYMENT_ID),
    "airwallex-dispute": (AIRWALLEX, "get_dispute", {}, DISPUTE_ID),
    "flutterwave-verify": (FLUTTERWAVE, "verify_payment", {}, PAYMENT_ID),
    "flutterwave-cancel": (FLUTTERWAVE_SUBSCRIPTIONS, "cancel_subscription", {}, SUBSCRIPTION_ID),
    "flutterwave-dispute": (FLUTTERWAVE_SUBSCRIPTIONS, "get_dispute", {}, DISPUTE_ID),
    "mercadopago-verify": (MERCADOPAGO, "verify_payment", {}, PAYMENT_ID),
    "mercadopago-refund": (MERCADOPAGO, "refund_payment", {}, PAYMENT_ID),
    "mercadopago-cancel": (MERCADOPAGO, "cancel_subscription", {}, SUBSCRIPTION_ID),
    "mercadopago-pause": (MERCADOPAGO, "pause_subscription", {}, SUBSCRIPTION_ID),
    "mercadopago-resume": (MERCADOPAGO, "resume_subscription", {}, SUBSCRIPTION_ID),
    "mercadopago-update-subscription": (MERCADOPAGO, "update_subscription", {"new_plan_id": "124"}, SUBSCRIPTION_ID),
    "mercadopago-update-plan": (MERCADOPAGO, "update_subscription", {"subscription_id": "777"}, NEW_PLAN_ID),
    "mercadopago-dispute": (MERCADOPAGO, "get_dispute", {}, DISPUTE_ID),
    "omise-verify": (OMISE, "verify_payment", {}, PAYMENT_ID),
    "omise-refund": (OMISE, "refund_payment", {}, PAYMENT_ID),
    "omise-dispute": (OMISE, "get_dispute", {}, DISPUTE_ID),
    "paddle-verify": (PADDLE, "verify_payment", {}, PAYMENT_ID),
    "paddle-update": (PADDLE_SUBSCRIPTIONS, "update_subscription", {"subscription_id": "sub_1"}, NEW_PLAN_ID),
    "paddle-pause": (PADDLE_SUBSCRIPTIONS, "pause_subscription", {}, SUBSCRIPTION_ID),
    "paddle-portal": (PADDLE_SUBSCRIPTIONS, "get_billing_portal", {}, USER_ID),
    "paypal-verify": (PAYPAL, "verify_payment", {}, PAYMENT_ID),
    "paypal-refund": (PAYPAL, "refund_payment", {}, PAYMENT_ID),
    "paystack-verify": (PAYSTACK, "verify_payment", {}, PAYMENT_ID),
    "paystack-cancel": (PAYSTACK_SUBSCRIPTIONS, "cancel_subscription", {}, SUBSCRIPTION_ID),
    "paystack-portal": (PAYSTACK_SUBSCRIPTIONS, "get_billing_portal", {}, USER_ID),
    "paystack-dispute": (PAYSTACK_SUBSCRIPTIONS, "get_dispute", {}, DISPUTE_ID),
    "razorpay-verify": (RAZORPAY, "verify_payment", {}, PAYMENT_ID),
    "razorpay-refund": (RAZORPAY, "refund_payment", {}, PAYMENT_ID),
    "razorpay-cancel": (RAZORPAY, "cancel_subscription", {}, SUBSCRIPTION_ID),
    "razorpay-update-subscription": (RAZORPAY, "update_subscription", {"new_plan_id": "plan_new"}, SUBSCRIPTION_ID),
    "razorpay-update-plan": (RAZORPAY, "update_subscription", {"subscription_id": "sub_1"}, NEW_PLAN_ID),
    "razorpay-pause": (RAZORPAY, "pause_subscription", {}, SUBSCRIPTION_ID),
    "razorpay-resume": (RAZORPAY, "resume_subscription", {}, SUBSCRIPTION_ID),
    "razorpay-dispute": (RAZORPAY, "get_dispute", {}, DISPUTE_ID),
    "razorpay-evidence": (RAZORPAY, "submit_dispute_evidence", {"evidence": {}}, DISPUTE_ID),
    "square-verify": (SQUARE, "verify_payment", {}, PAYMENT_ID),
    "square-refund": (SQUARE, "refund_payment", {}, PAYMENT_ID),
    "square-cancel": (SQUARE, "cancel_subscription", {}, SUBSCRIPTION_ID),
    "square-update-subscription": (SQUARE, "update_subscription", {"new_plan_id": "var_new"}, SUBSCRIPTION_ID),
    "square-update-plan": (SQUARE, "update_subscription", {"subscription_id": "sub_1"}, NEW_PLAN_ID),
    "square-pause": (SQUARE, "pause_subscription", {}, SUBSCRIPTION_ID),
    "square-resume": (SQUARE, "resume_subscription", {}, SUBSCRIPTION_ID),
    "square-dispute": (SQUARE, "get_dispute", {}, DISPUTE_ID),
    "square-evidence": (SQUARE, "submit_dispute_evidence", {"evidence": {"evidence_text": "..."}}, DISPUTE_ID),
    "square-evidence-text": (SQUARE, "submit_dispute_evidence", {"dispute_id": "disp_1", "evidence": {}},
                             "MISSING_EVIDENCE_TEXT"),
    "stripe-verify": (STRIPE, "verify_payment", {}, PAYMENT_ID),
    "stripe-refund": (STRIPE, "refund_payment", {}, PAYMENT_ID),
    "stripe-portal": (STRIPE, "get_billing_portal", {}, USER_ID),
    "stripe-cancel": (STRIPE, "cancel_subscription", {}, SUBSCRIPTION_ID),
    "stripe-update-subscription": (STRIPE, "update_subscription", {"new_plan_id": "price_new"}, SUBSCRIPTION_ID),
    "stripe-update-plan": (STRIPE, "update_subscription", {"subscription_id": "sub_1"}, NEW_PLAN_ID),
    "stripe-pause": (STRIPE, "pause_subscription", {}, SUBSCRIPTION_ID),
    "stripe-resume": (STRIPE, "resume_subscription", {}, SUBSCRIPTION_ID),
    "stripe-dispute": (STRIPE, "get_dispute", {}, DISPUTE_ID),
    "stripe-evidence": (STRIPE, "submit_dispute_evidence", {"evidence": {}}, DISPUTE_ID),
    "stripe-connect-verify": (STRIPE_CONNECT, "verify_payment", {}, PAYMENT_ID),
    "stripe-connect-refund": (STRIPE_CONNECT, "refund_payment", {}, PAYMENT_ID),
    "stripe-connect-fee": (STRIPE_CONNECT, "update_merchant_fee", {}, USER_ID),
    "stripe-connect-account": (STRIPE_CONNECT, "create_merchant_account", {}, USER_ID),
    "telr-verify": (TELR, "verify_payment", {}, PAYMENT_ID),
    "xendit-verify": (XENDIT, "verify_payment", {}, PAYMENT_ID),
    "xendit-refund": (XENDIT, "refund_payment", {}, PAYMENT_ID),
}


@pytest.mark.parametrize("case", list(CASES))
async def test_a_missing_parameter_is_a_400_naming_it(case):
    make_provider, method, params, code = CASES[case]
    with pytest.raises(KirakException) as ei:
        await getattr(make_provider(), method)(params)
    assert (ei.value.code, ei.value.status_code) == (code, 400)
