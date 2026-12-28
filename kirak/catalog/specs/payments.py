# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Payments module and its built-in providers."""
from kirak.catalog.types import (
    ARRAY,
    BOOLEAN,
    DESTRUCTIVE,
    INTEGER,
    NUMBER,
    OBJECT,
    STRING,
    WRITE,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
    ProviderKindSpec,
    ProviderSpec,
    SecretSpec,
    SettingSpec,
)

_SUCCESS_URL = SettingSpec(
    "success_url", STRING, "Redirect after a successful payment; a path is prefixed with base_url. "
    "Overrides payments.success_url.",
    default="/payment/success",
)
_CANCEL_URL = SettingSpec(
    "cancel_url", STRING, "Redirect after a cancelled payment; a path is prefixed with base_url. "
    "Overrides payments.cancel_url.",
    default="/payment/cancel",
)
_TIMEOUT = SettingSpec(
    "timeout", NUMBER, "Seconds one gateway call may take before it fails with 502.",
    default=15,
)
# Stripe sends the buyer's browser to these from its own site, so it refuses a relative URL: a path
# works only through base_url. Checkout and the saved-method setup page need them.
_STRIPE_SUCCESS_URL = SettingSpec(
    "success_url", STRING,
    "URL Stripe returns the buyer to after a successful payment; a path is prefixed with base_url. "
    "Stripe refuses a relative URL, so a path without base_url cannot create a checkout. "
    "Overrides payments.success_url.",
    default="/payment/success",
)
_STRIPE_CANCEL_URL = SettingSpec(
    "cancel_url", STRING,
    "URL Stripe returns the buyer to after a cancelled payment; a path is prefixed with base_url. "
    "Stripe refuses a relative URL, so a path without base_url cannot create a checkout. "
    "Overrides payments.cancel_url.",
    default="/payment/cancel",
)

STRIPE = ProviderSpec(
    type="stripe",
    website="https://stripe.com/",
    summary="Stripe Checkout, subscriptions, saved payment methods, off-session charges and disputes.",
    class_path="kirak.payments.services.stripe:StripeProvider",
    verifies="GET /v1/balance",
    settings=(_STRIPE_SUCCESS_URL, _STRIPE_CANCEL_URL, _TIMEOUT),
    secrets=(
        SecretSpec("secret_key", "Stripe secret API key (sk_live_... or sk_test_...)."),
        SecretSpec("webhook_secret", "Webhook signing secret (whsec_...); without it every webhook is refused.",
                   required=False),
    ),
    capabilities=(
        "SupportsSubscriptionLifecycle", "SupportsCancelSubscription", "SupportsUpdateSubscription",
        "SupportsPause", "SupportsPaymentMethods", "SupportsOffSessionCharge",
        "SupportsDisputes", "SupportsDisputeRead", "SupportsDisputeEvidence",
        "SupportsPlanCatalog",
    ),
)

STRIPE_CONNECT = ProviderSpec(
    type="stripe_connect",
    website="https://stripe.com/connect",
    summary="Stripe Connect marketplace: merchant onboarding, checkout on behalf of merchants, platform fees.",
    class_path="kirak.payments.services.stripe_connect:StripeConnectProvider",
    verifies="GET /v1/account (the platform account)",
    settings=(
        _TIMEOUT,
        _STRIPE_SUCCESS_URL,
        _STRIPE_CANCEL_URL,
        SettingSpec("refresh_url", STRING, "Onboarding URL Stripe sends a merchant back to when a link "
                    "expired; a path is prefixed with base_url.", default="/connect/onboard/refresh"),
        SettingSpec("return_url", STRING, "URL Stripe sends a merchant to after onboarding; a path is "
                    "prefixed with base_url.", default="/connect/onboard/return"),
        SettingSpec("platform_fee_percent", NUMBER, "Platform fee, in percent (0 to 100), of a merchant "
                    "onboarded without one. update_merchant_fee sets a merchant's own.", default=10.0),
    ),
    secrets=(
        SecretSpec("secret_key", "Stripe secret API key of the platform account."),
        SecretSpec("webhook_secret", "Signing secret of the connected-accounts webhook endpoint.", required=False),
        SecretSpec("platform_webhook_secret",
                   "Signing secret of the platform-account webhook endpoint (checkout, refunds, saved methods).",
                   required=False),
    ),
    capabilities=("SupportsPaymentMethods", "SupportsOffSessionCharge"),
)

RAZORPAY = ProviderSpec(
    type="razorpay",
    website="https://razorpay.com/",
    summary="Razorpay payments, subscriptions, saved payment methods (mandates) and disputes.",
    class_path="kirak.payments.services.razorpay:RazorpayProvider",
    verifies="GET /v1/payments?count=1",
    pip_extra="payments-razorpay",
    install_check="razorpay",
    settings=(_SUCCESS_URL, _CANCEL_URL, _TIMEOUT),
    secrets=(
        SecretSpec("key_id", "Razorpay key ID (rzp_live_... or rzp_test_...)."),
        SecretSpec("key_secret", "Razorpay key secret."),
        SecretSpec("webhook_secret", "Webhook secret; needed to verify webhooks.", required=False),
    ),
    capabilities=(
        "SupportsSubscriptionLifecycle", "SupportsCancelSubscription", "SupportsUpdateSubscription",
        "SupportsPause", "SupportsPaymentMethods", "SupportsOffSessionCharge",
        "SupportsDisputes", "SupportsDisputeRead", "SupportsDisputeEvidence",
    ),
)

SQUARE = ProviderSpec(
    type="square",
    website="https://squareup.com/",
    summary="Square payments, subscriptions, saved cards and disputes.",
    class_path="kirak.payments.services.square:SquareProvider",
    verifies="GET /v2/locations/<location_id>",
    pip_extra="payments-square",
    install_check="square",
    settings=(
        _TIMEOUT,
        SettingSpec("location_id", STRING, "Square location that takes the payments.", required=True),
        SettingSpec("environment", STRING, "\"sandbox\" or \"production\".", default="sandbox"),
        SettingSpec("webhook_notification_url", STRING,
                    "The exact public URL Square posts webhooks to; part of the signature check."),
        _SUCCESS_URL,
        _CANCEL_URL,
    ),
    secrets=(
        SecretSpec("access_token", "Square access token (production or sandbox)."),
        SecretSpec("webhook_signature_key", "Webhook signature key; needed to verify webhooks.", required=False),
    ),
    capabilities=(
        "SupportsSubscriptionLifecycle", "SupportsCancelSubscription", "SupportsUpdateSubscription",
        "SupportsPause", "SupportsPaymentMethods", "SupportsOffSessionCharge",
        "SupportsDisputes", "SupportsDisputeRead", "SupportsDisputeEvidence",
    ),
)

PAYPAL = ProviderSpec(
    type="paypal",
    website="https://www.paypal.com/",
    summary="PayPal Checkout: one-time payments, subscriptions, vaulted PayPal accounts, off-session charges "
            "and disputes.",
    class_path="kirak.payments.services.paypal:PayPalProvider",
    verifies="POST /v1/oauth2/token; then GET the webhook named by webhook_id",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"sandbox\" or \"live\".", default="sandbox"),
        _SUCCESS_URL,
        _CANCEL_URL,
    ),
    secrets=(
        SecretSpec("client_id", "PayPal REST app client ID."),
        SecretSpec("client_secret", "PayPal REST app secret."),
        SecretSpec("webhook_id", "ID of the webhook registered in the app; needed to verify webhooks.",
                   required=False),
    ),
    capabilities=(
        "SupportsSubscriptionLifecycle", "SupportsCancelSubscription", "SupportsUpdateSubscription",
        "SupportsPause", "SupportsPaymentMethods", "SupportsOffSessionCharge",
        "SupportsDisputes", "SupportsDisputeRead", "SupportsDisputeEvidence",
    ),
)

PADDLE = ProviderSpec(
    type="paddle",
    website="https://www.paddle.com/",
    summary="Paddle Billing (merchant of record): one-time payments, subscriptions and one-time charges "
            "on a subscription.",
    class_path="kirak.payments.services.paddle:PaddleProvider",
    verifies="GET /event-types",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"sandbox\" or \"production\".", default="sandbox"),
        SettingSpec("default_tax_category", STRING,
                    "Tax category of the product created for a payment without price_id.", default="standard"),
        SettingSpec("checkout_url", STRING,
                    "Approved page that loads Paddle.js; the account's default payment link otherwise."),
    ),
    secrets=(
        SecretSpec("api_key", "Paddle API key."),
        SecretSpec("webhook_secret", "Secret of the notification destination; needed to verify webhooks.",
                   required=False),
    ),
    capabilities=(
        "SupportsSubscriptionLifecycle", "SupportsCancelSubscription", "SupportsUpdateSubscription",
        "SupportsPause", "SupportsOffSessionCharge",
    ),
)

PAYSTACK = ProviderSpec(
    type="paystack",
    website="https://paystack.com/",
    summary="Paystack: one-time payments, subscriptions, saved cards, off-session charges and disputes "
            "(read-only).",
    class_path="kirak.payments.services.paystack:PaystackProvider",
    verifies="GET /balance",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"test\" or \"live\"; must match the secret key.", default="test"),
        _SUCCESS_URL,
    ),
    secrets=(
        SecretSpec("secret_key", "Paystack secret key (sk_test_... or sk_live_...); also verifies webhooks."),
    ),
    capabilities=(
        "SupportsCancelSubscription", "SupportsPaymentMethods", "SupportsOffSessionCharge", "SupportsDisputeRead",
    ),
)

FLUTTERWAVE = ProviderSpec(
    type="flutterwave",
    website="https://flutterwave.com/",
    summary="Flutterwave (API v3): one-time payments, subscriptions, saved cards, off-session charges and "
            "disputes (read-only).",
    class_path="kirak.payments.services.flutterwave:FlutterwaveProvider",
    verifies="GET /v3/balances",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"test\" or \"live\"; must match the secret key.", default="test"),
        SettingSpec("country", STRING, "Two-letter country code of the account; needed for off-session charges."),
        _SUCCESS_URL,
    ),
    secrets=(
        SecretSpec("secret_key", "Flutterwave secret key (FLWSECK_TEST-... or FLWSECK-...)."),
        SecretSpec("secret_hash", "Secret hash set on the webhook; verifies webhooks."),
    ),
    capabilities=(
        "SupportsCancelSubscription", "SupportsPaymentMethods", "SupportsOffSessionCharge", "SupportsDisputeRead",
    ),
)

MERCADOPAGO = ProviderSpec(
    type="mercadopago",
    website="https://www.mercadopago.com/",
    summary="Mercado Pago: Checkout Pro payments, subscriptions (preapprovals) and disputes (read-only).",
    class_path="kirak.payments.services.mercadopago:MercadoPagoProvider",
    verifies="GET /users/me",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"sandbox\" or \"production\".", default="sandbox"),
        _SUCCESS_URL,
    ),
    secrets=(
        SecretSpec("access_token", "Mercado Pago access token."),
        SecretSpec("webhook_secret", "Secret signature of the webhook; verifies webhooks."),
    ),
    capabilities=(
        "SupportsSubscriptionLifecycle", "SupportsCancelSubscription", "SupportsUpdateSubscription",
        "SupportsPause", "SupportsDisputeRead",
    ),
)

XENDIT = ProviderSpec(
    type="xendit",
    website="https://www.xendit.co/",
    summary="Xendit Invoices: one-time payments and refunds.",
    class_path="kirak.payments.services.xendit:XenditProvider",
    verifies="GET /balance",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"test\" or \"live\"; must match the secret key.", default="test"),
        _SUCCESS_URL,
    ),
    secrets=(
        SecretSpec("secret_key", "Xendit secret API key (xnd_development_... or xnd_production_...)."),
        SecretSpec("callback_token", "Callback verification token; verifies webhooks."),
    ),
)

AIRWALLEX = ProviderSpec(
    type="airwallex",
    website="https://www.airwallex.com/",
    summary="Airwallex Payment Links: one-time payments, refunds and disputes (read-only).",
    class_path="kirak.payments.services.airwallex:AirwallexProvider",
    verifies="POST /api/v1/authentication/login",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"sandbox\" or \"production\".", default="sandbox"),
    ),
    secrets=(
        SecretSpec("client_id", "Airwallex API client ID."),
        SecretSpec("api_key", "Airwallex API key."),
        SecretSpec("webhook_secret", "Secret of the webhook; verifies webhooks."),
    ),
    capabilities=("SupportsDisputeRead",),
)

OMISE = ProviderSpec(
    type="omise",
    website="https://www.omise.co/",
    summary="Omise (Opn Payments) Links: one-time payments, refunds and disputes (read-only).",
    class_path="kirak.payments.services.omise:OmiseProvider",
    verifies="GET /account",
    settings=(
        _TIMEOUT,
        SettingSpec("environment", STRING, "\"test\" or \"live\"; must match the secret key.", default="test"),
    ),
    secrets=(
        SecretSpec("secret_key", "Omise secret key (skey_test_... or skey_...)."),
        SecretSpec("webhook_secret",
                   "Base64 webhook secret; without it each webhook is verified by reading its event back.",
                   required=False),
    ),
    capabilities=("SupportsDisputeRead",),
)

TELR = ProviderSpec(
    type="telr",
    website="https://telr.com/",
    summary="Telr Hosted Payment Page: one-time payments; refunds made in the Telr admin are recorded.",
    class_path="kirak.payments.services.telr:TelrProvider",
    verifies="None: Telr has no read-only call; the offline checks run",
    settings=(
        _TIMEOUT,
        SettingSpec("store_id", STRING, "Numeric Telr store ID.", required=True),
        SettingSpec("environment", STRING, "\"test\" or \"live\".", default="test"),
        SettingSpec("success_url", STRING,
                    "Absolute URL Telr returns the buyer to after paying, declining or cancelling.",
                    required=True),
    ),
    secrets=(
        SecretSpec("auth_key", "Authentication key of the Hosted Payment Page."),
        SecretSpec("advice_secret", "Secret key of the transaction advice; verifies webhooks."),
    ),
)

PROVIDERS = {spec.type: spec for spec in (
    STRIPE, STRIPE_CONNECT, RAZORPAY, SQUARE, PAYPAL, PADDLE, PAYSTACK, FLUTTERWAVE, MERCADOPAGO, XENDIT,
    AIRWALLEX, OMISE, TELR,
)}

# Operation parameters. A ParamSpec with providers is read by those provider types only;
# the others ignore it.
_CONNECT = "stripe_connect"
_PROVIDER = ParamSpec("provider", STRING, "Provider instance name. Default: the default instance.",
                      instances="payments")
_USER_ID = ParamSpec("user_id", STRING, "The user the payment is for.", required=True)
_AMOUNT = ParamSpec("amount", INTEGER, "In the currency's smallest unit: 2999 is 29.99 USD.", required=True)
_CURRENCY = ParamSpec("currency", STRING, "ISO 4217 code, e.g. USD.", required=True)
_NAME = ParamSpec("name", STRING, "Product or plan name shown to the buyer.", required=True)
_DESCRIPTION = ParamSpec("description", STRING, "Longer description shown to the buyer.",
                         providers=("omise", "paddle", "razorpay", "square", "stripe", _CONNECT))
_PAYMENT_EMAIL = ParamSpec("payment_email", STRING, "The buyer's email, prefilled at checkout.")
_PAYMENT_META = ParamSpec("payment_meta", OBJECT, "Your own data, stored on the transaction.")
_IDEMPOTENCY_KEY = ParamSpec(
    "idempotency_key", STRING, "Repeating a call with the same key returns the first result (with its url) "
    "instead of paying again; the same key for a different payment is refused (409).",
)
_CONSENT = ParamSpec(
    "consent", OBJECT, "The buyer's consent to future charges: {\"text_version\": \"<version of the text "
    "they agreed to>\"}. Required to save a payment method.",
)
_SUBSCRIPTION_ID = ParamSpec("subscription_id", STRING, "The provider's subscription id.", required=True)
_REASON = ParamSpec("reason", STRING, "Reason recorded with the provider.", providers=("paypal",))
_MERCHANT_USER_ID = ParamSpec("merchant_user_id", STRING, "The seller's user id, whose connected account "
                              "receives the payment.")
_STRIPE_ACCOUNT_ID = ParamSpec("stripe_account_id", STRING, "The seller's connected account id (acct_...). "
                               "Admin or system only.")
# The fields list_payment_methods returns (PUBLIC_METHOD_FIELDS in payments/operations/payment_methods.py).
_PUBLIC_METHOD_FIELDS = ('id', 'payment_service', 'method_type', 'brand', 'last4', 'exp_month', 'exp_year', 'is_default', 'status')
_PAYMENT_METHOD_ID = ParamSpec("payment_method_id", STRING, "The saved method's id, from list_payment_methods.",
                               format="uuid", required=True)

_CHECKOUT_PARAMS = (
    _USER_ID, _AMOUNT, _CURRENCY, _NAME,
    ParamSpec("type", STRING, "One payment, or a subscription (amount may then be 0: the plan sets the "
              "price, and the transaction records the plan's).", required=True, enum=("one_time", "subscription")),
    ParamSpec("quantity", INTEGER, "Number of units.", default=1),
    _PAYMENT_META, _IDEMPOTENCY_KEY, _PROVIDER,
)

# What each operation answers with: the JSON Schema of the success envelope's `data` (OperationSpec.result).
# openapi.json publishes it as the route's 200 answer and MCP checks a tool's result against it. Every
# provider sends the keys listed; a provider may add its own (the gateway's ids and objects), so none
# is refused. `examples` give API docs and Studio their sample values.
_NULLABLE_STRING = ["string", "null"]
_ROW_ID = {"type": "string", "format": "uuid", "description": "The transaction's id in your database.",
           "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"]}
_REFERENCE = {"type": "string", "description": "Kirak's reference sent to the gateway with the payment.",
              "examples": ["kirak-8f3a2c1d9e4b4f0a9c1d2e3f4a5b6c7d"]}
_STATUS = {"type": _NULLABLE_STRING, "examples": ["completed"]}
_GATEWAY_STATUS = {"type": ["string", "null"], "description": "The gateway's own status, when it differs."}


def _result(properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


# A started checkout: initiate_payment and connect_checkout
_CHECKOUT_RESULT = _result({
    "url": {"type": "string", "description": "Send the buyer here to pay.",
            "examples": ["https://checkout.stripe.com/c/pay/cs_test_..."]},
    "transaction_id": _ROW_ID,
    "reference": _REFERENCE,
    "subscription_id": {"type": "string", "description": "A subscription checkout, on providers that make "
                        "the subscription first.", "examples": ["sub_1Q..."]},
    "payment_status": {**_STATUS, "description": "Set on a retry with the same idempotency_key, which "
                       "answers with the first call's answer.", "examples": ["pending"]},
}, required=("transaction_id",))
# A subscription change: cancel, update, pause, resume
_SUBSCRIPTION_RESULT = _result({
    "subscription_id": {"type": "string", "examples": ["sub_1Q..."]},
    "status": {"type": _NULLABLE_STRING, "description": "The subscription's status after the change.",
               "examples": ["active"]},
}, required=("subscription_id",))
_DISPUTE_ID = {"type": ["string", "integer"], "description": "The gateway's dispute id: a number on Paystack "
               "and Flutterwave.", "examples": ["dp_1Q..."]}

OPERATIONS = (
    OperationSpec(
        "initiate_payment", "Start a hosted checkout for a one-time payment or a subscription; returns the "
        "URL to send the buyer to and the transaction id.", effect=WRITE,
        params=_CHECKOUT_PARAMS + (
            _DESCRIPTION,
            ParamSpec("payment_email", STRING, _PAYMENT_EMAIL.description, providers=(
                "airwallex", "flutterwave", "mercadopago", "omise", "paddle", "paypal", "paystack",
                "razorpay", "square", "stripe", "telr", "xendit",
            )),
            ParamSpec("subscription_plan_id", STRING, "The provider's plan id; required for a subscription.",
                      providers=("flutterwave", "mercadopago", "paypal", "paystack", "razorpay", "stripe")),
            ParamSpec("save_payment_method", BOOLEAN, "Also save the method for later off-session charges; "
                      "needs consent.", providers=("flutterwave", "paypal", "paystack", "square", "stripe")),
            ParamSpec("consent", OBJECT, _CONSENT.description,
                      providers=("flutterwave", "paypal", "paystack", "square", "stripe")),
            ParamSpec("price_id", STRING, "Paddle price id; the transaction records its price.", providers=("paddle",)),
            ParamSpec("subscription_plan_variation_id", STRING, "Square plan variation id.", providers=("square",)),
            ParamSpec("total_count", INTEGER, "Number of billing cycles of a subscription.",
                      providers=("razorpay",)),
            ParamSpec("customer_name", STRING, "The buyer's name.", providers=("razorpay",)),
            ParamSpec("customer_phone", STRING, "The buyer's phone number.", providers=("razorpay",)),
            ParamSpec("customer_email", STRING, "The buyer's email.", providers=(_CONNECT,)),
            ParamSpec("merchant_user_id", STRING, _MERCHANT_USER_ID.description, providers=(_CONNECT,)),
            ParamSpec("stripe_account_id", STRING, _STRIPE_ACCOUNT_ID.description, providers=(_CONNECT,)),
        ),
        result=_CHECKOUT_RESULT,
    ),
    OperationSpec(
        "verify_payment", "The current status of a payment: status is the transaction's payment_status (the "
        "same set on every provider), with its transaction_id, amount and currency, and the provider's own status in "
        "gateway_status. With some providers this also completes it (PayPal captures an approved order).", effect=WRITE,
        params=(
            ParamSpec("payment_id", STRING, "The id the return page has: the provider's payment id, or a Stripe "
                      "Checkout Session id, a Square or PayPal order id.", required=True),
            _PROVIDER,
            ParamSpec("flutterwave_transaction_id", STRING, "Flutterwave transaction id, when known.",
                      providers=("flutterwave",)),
            ParamSpec("mercadopago_payment_id", STRING, "Mercado Pago payment id from the return URL.",
                      providers=("mercadopago",)),
            ParamSpec("status", STRING, "Status from the Mercado Pago return URL.", providers=("mercadopago",)),
            ParamSpec("stripe_account_id", STRING, _STRIPE_ACCOUNT_ID.description, providers=(_CONNECT,)),
        ),
        result=_result({
            "status": {**_STATUS, "description": "The transaction's payment_status; null when your database "
                       "has no row for the payment."},
            "gateway_status": _GATEWAY_STATUS,
            "transaction_id": _ROW_ID,
            "payment_status": _STATUS,
            "amount": {"type": ["integer", "null"], "description": "In the currency's smallest unit.",
                       "examples": [2999]},
            "currency": {"type": _NULLABLE_STRING, "examples": ["USD"]},
        }, required=("status",)),
    ),
    OperationSpec(
        "refund_payment", "Refund a completed payment in full or in part; status is succeeded, requested or "
        "failed (the provider's own in gateway_status). Admin or system only.",
        effect=DESTRUCTIVE,
        params=(
            ParamSpec("payment_id", STRING, "The provider's payment id.", required=True),
            ParamSpec("amount", INTEGER, "Partial refund in the smallest unit, at least 1 and at most what is left. "
                      "Omit for a full refund."),
            ParamSpec("currency", STRING, "Currency of amount. Default: the original payment's currency."),
            _PROVIDER,
            ParamSpec("reason", STRING, "Reason recorded with the provider.",
                      providers=("airwallex", "paddle", "square", "xendit")),
            ParamSpec("idempotency_key", STRING, "A retried call with the same key refunds once and returns the "
                      "first result."),
        ),
        result=_result({
            "refund_id": {"type": ["string", "null"], "examples": ["re_1Q..."]},
            "status": {"type": "string", "description": "succeeded once the refund is recorded, else requested "
                       "or failed.", "examples": ["succeeded"]},
            "gateway_status": _GATEWAY_STATUS,
            "idempotent_replay": {"type": "boolean", "description": "A retry with the same idempotency_key: the "
                                  "first call's answer."},
        }),
    ),
    OperationSpec(
        "get_billing_portal", "A provider-hosted page where the subscriber manages invoices, payment method "
        "and cancellation.", effect=WRITE, providers=("stripe", "paddle", "paystack"),
        params=(
            _USER_ID, _PROVIDER,
            ParamSpec("return_url", STRING, "Where the portal's back link goes: an absolute URL, required by "
                      "Stripe.", providers=("stripe",)),
        ),
        result=_result({
            "portal_url": {"type": "string", "description": "Send the customer here to manage their billing.",
                           "examples": ["https://billing.stripe.com/p/session/..."]},
        }),
    ),
    OperationSpec(
        "onboard_merchant", "Create a Stripe Connect account for a seller.", effect=WRITE, providers=(_CONNECT,),
        params=(
            ParamSpec("user_id", STRING, "The seller's user id.", required=True),
            ParamSpec("email", STRING, "The seller's email."),
            ParamSpec("country", STRING, "ISO country code of the account.", default="US"),
            ParamSpec("platform_fee_percent", NUMBER, "The seller's platform fee in percent (0 to 100). "
                      "Default: the instance's platform_fee_percent. Admin or system only; ignored for others."),
            _PROVIDER,
        ),
        result=_result({
            "stripe_account_id": {"type": "string", "examples": ["acct_1Q..."]},
            "onboarding_url": {"type": "string", "description": "Send the seller here to finish onboarding."},
            "onboarding_complete": {"type": "boolean"},
            "charges_enabled": {"type": "boolean"},
            "link_expires_at": {"type": "integer", "description": "Unix time the onboarding link expires."},
        }, required=("stripe_account_id", "onboarding_url")),
    ),
    OperationSpec(
        "create_onboarding_link", "A Stripe-hosted onboarding link for a seller's account. Give user_id or "
        "stripe_account_id.", effect=WRITE, providers=(_CONNECT,),
        params=(
            ParamSpec("user_id", STRING, "The seller's user id."),
            _STRIPE_ACCOUNT_ID, _PROVIDER,
        ),
        result=_result({
            "url": {"type": "string", "description": "Send the seller here to finish onboarding."},
            "expires_at": {"type": "integer", "description": "Unix time the link expires.",
                           "examples": [1767225600]},
            "stripe_account_id": {"type": "string", "examples": ["acct_1Q..."]},
        }, required=("url",)),
    ),
    OperationSpec(
        "get_merchant_status", "Whether a seller's account can take payments and receive payouts. Give user_id "
        "or stripe_account_id.", providers=(_CONNECT,),
        params=(
            ParamSpec("user_id", STRING, "The seller's user id."),
            _STRIPE_ACCOUNT_ID, _PROVIDER,
        ),
        result=_result({
            "stripe_account_id": {"type": "string", "examples": ["acct_1Q..."]},
            "charges_enabled": {"type": "boolean"},
            "payouts_enabled": {"type": "boolean"},
            "details_submitted": {"type": "boolean"},
            "onboarding_complete": {"type": "boolean"},
            "account_status": {"type": "string", "description": "active or pending.", "examples": ["active"]},
        }),
    ),
    OperationSpec(
        "connect_checkout", "A checkout that pays a seller's connected account, minus the platform fee.",
        effect=WRITE, providers=(_CONNECT,),
        params=_CHECKOUT_PARAMS + (
            _MERCHANT_USER_ID, _STRIPE_ACCOUNT_ID,
            ParamSpec("description", STRING, _DESCRIPTION.description),
            ParamSpec("customer_email", STRING, "The buyer's email."),
        ),
        result=_CHECKOUT_RESULT,
    ),
    OperationSpec(
        "update_merchant_fee", "Set a seller's platform fee. Admin or system only.", effect=WRITE,
        providers=(_CONNECT,),
        params=(
            ParamSpec("user_id", STRING, "The seller's user id.", required=True),
            ParamSpec("platform_fee_percent", NUMBER, "The seller's platform fee in percent (0 to 100).",
                      required=True),
            _PROVIDER,
        ),
        result=_result({
            "user_id": {"type": "string", "format": "uuid", "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"]},
            "platform_fee_percent": {"type": "number", "examples": [10]},
        }),
    ),
    OperationSpec(
        "webhook", "Process a provider's webhook: checks the signature and records the event. Called with "
        "the provider's own request.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("service", STRING, "The provider instance the webhook is for.", required=True,
                      instances="payments"),
            ParamSpec("provider", STRING, "Alias of service.", instances="payments"),
            ParamSpec("payload", STRING, "The raw request body.", required=True, format="binary"),
            ParamSpec("headers", OBJECT, "The request headers."),
            ParamSpec("signature", STRING, "The signature header value."),
            ParamSpec("query", OBJECT, "The query parameters.", providers=("mercadopago",)),
        ),
    ),
    OperationSpec(
        "cancel_subscription", "Cancel a subscription, now or at the end of the paid period. A cancel at the "
        "period end keeps the subscription's status until expires_on and sets its cancel_at_period_end.",
        effect=DESTRUCTIVE,
        capability="SupportsCancelSubscription",
        params=(
            _SUBSCRIPTION_ID,
            ParamSpec("at_period_end", BOOLEAN, "Cancel when the paid period ends instead of now.",
                      providers=("flutterwave", "mercadopago", "paddle", "paypal", "paystack", "razorpay",
                                 "stripe")),
            _REASON, _PROVIDER,
        ),
        result=_SUBSCRIPTION_RESULT,
    ),
    OperationSpec(
        "update_subscription", "Move a subscription to another plan or quantity.", effect=WRITE,
        capability="SupportsUpdateSubscription",
        params=(
            _SUBSCRIPTION_ID,
            ParamSpec("new_plan_id", STRING, "The provider's id of the new plan.", required=True),
            ParamSpec("quantity", INTEGER, "New quantity.",
                      providers=("mercadopago", "paddle", "paypal", "razorpay", "stripe")),
            ParamSpec("proration_billing_mode", STRING, "How Paddle bills the change.", providers=("paddle",),
                      enum=("prorated_immediately", "prorated_next_billing_period", "full_immediately",
                            "full_next_billing_period", "do_not_bill"), default="prorated_immediately"),
            ParamSpec("schedule_change_at", STRING, "When Razorpay applies the change.", providers=("razorpay",),
                      enum=("now", "cycle_end"), default="now"),
            _PROVIDER,
        ),
        result=_SUBSCRIPTION_RESULT,
    ),
    OperationSpec(
        "pause_subscription", "Pause billing of a subscription.", effect=WRITE, capability="SupportsPause",
        params=(
            _SUBSCRIPTION_ID,
            ParamSpec("at_period_end", BOOLEAN, "Pause when the paid period ends instead of now.",
                      providers=("paddle",)),
            _REASON, _PROVIDER,
        ),
        result=_SUBSCRIPTION_RESULT,
    ),
    OperationSpec(
        "resume_subscription", "Make a subscription renew normally again: resume a paused one and remove a "
        "cancel scheduled for the period end (not on Razorpay, which cannot undo one: 501). The result's undid "
        "lists what changed: pause, scheduled_cancel, or nothing. An ended subscription answers 409 "
        "SUBSCRIPTION_ENDED.", effect=WRITE, capability="SupportsPause",
        params=(_SUBSCRIPTION_ID, _REASON, _PROVIDER),
        result=_result({
            **_SUBSCRIPTION_RESULT["properties"],
            "undid": {"type": "array", "items": {"type": "string"}, "description": "What resuming undid: pause "
                      "and / or scheduled_cancel; empty when it was renewing normally.", "examples": [["pause"]]},
        }, required=("subscription_id",)),
    ),
    OperationSpec(
        "get_dispute", "A dispute (chargeback) and its status: needs_response, under_review, won, lost or closed "
        "(the provider's own in gateway_status). Admin or system only.",
        capability="SupportsDisputeRead",
        params=(ParamSpec("dispute_id", STRING, "The provider's dispute id.", required=True), _PROVIDER),
        result=_result({
            "dispute_id": _DISPUTE_ID,
            "status": {"type": _NULLABLE_STRING, "examples": ["needs_response"]},
            "dispute": {"type": "object", "description": "The gateway's dispute object."},
        }, required=("dispute_id",)),
    ),
    OperationSpec(
        "submit_dispute_evidence", "Send evidence for a dispute to the provider. Admin or system only.",
        effect=WRITE, capability="SupportsDisputeEvidence",
        params=(
            ParamSpec("dispute_id", STRING, "The provider's dispute id.", required=True),
            ParamSpec("evidence", OBJECT, "Evidence fields as the provider names them.", required=True),
            ParamSpec("amount", INTEGER, "Amount contested, in the smallest unit.", providers=("razorpay",)),
            ParamSpec("currency", STRING, "Currency of amount.", providers=("razorpay",)),
            ParamSpec("files", ARRAY, "Optional evidence files: {\"filename\", \"content\" (base64), "
                      "\"content_type\"} each.", items=OBJECT, providers=("paypal",)),
            _PROVIDER,
        ),
        result=_result({"dispute_id": _DISPUTE_ID, "status": {"type": _NULLABLE_STRING}},
                       required=("dispute_id",)),
    ),
    OperationSpec(
        "setup_payment_method", "Start saving a payment method without paying: returns the provider page "
        "where the buyer authorizes it.", effect=WRITE, capability="SupportsPaymentMethods",
        params=(
            _USER_ID,
            ParamSpec("consent", OBJECT, _CONSENT.description, required=True),
            ParamSpec("currency", STRING, "Currency the method will be charged in."),
            _PAYMENT_EMAIL, _PROVIDER,
            ParamSpec("return_url", STRING, "Where the buyer returns after authorizing.",
                      providers=("stripe", _CONNECT)),
            ParamSpec("method", STRING, "Kind of mandate, e.g. card, upi or emandate.", default="card",
                      providers=("razorpay",)),
            ParamSpec("max_amount", INTEGER, "Largest charge the mandate allows, in the smallest unit.",
                      providers=("razorpay",)),
            ParamSpec("customer_name", STRING, "The buyer's name.", providers=("razorpay",)),
            ParamSpec("customer_phone", STRING, "The buyer's phone number.", providers=("razorpay",)),
            ParamSpec("description", STRING, "Description shown to the buyer.", providers=("razorpay",)),
        ),
        result=_result({
            "url": {"type": "string", "description": "Send the user here to save a payment method."},
            "session_id": {"type": "string"},
        }),
    ),
    OperationSpec(
        "attach_payment_method", "Save a payment method the client tokenized with the provider's SDK.",
        effect=WRITE, capability="SupportsPaymentMethods",
        params=(
            _USER_ID,
            ParamSpec("payment_method_token", STRING, "The token from the provider's client SDK.", required=True),
            ParamSpec("consent", OBJECT, _CONSENT.description, required=True),
            _PAYMENT_EMAIL, _PROVIDER,
        ),
        result=_result({
            "payment_method_id": {"type": "string", "format": "uuid", "description": "The saved method's id, for "
                                  "list_payment_methods and charge_off_session.", "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"]},
            "gateway_method_id": {"type": "string", "examples": ["pm_1Q..."]},
        }, required=("payment_method_id",)),
    ),
    OperationSpec(
        "list_payment_methods", "A user's saved payment methods: brand, last4, expiry, default.",
        params=(ParamSpec("user_id", STRING, "The user whose methods to list.", required=True),),
        result={"type": "object", "properties": {"payment_methods": {"type": "array", "items": {
            "type": "object", "properties": {name: {} for name in _PUBLIC_METHOD_FIELDS},
        }}}},
    ),
    OperationSpec(
        "detach_payment_method", "Remove a saved payment method at the provider and here.", effect=DESTRUCTIVE,
        capability="SupportsPaymentMethods",
        params=(_PAYMENT_METHOD_ID,),
        result={"type": "object", "properties": {"payment_method_id": {}, "status": {"type": "string"}}},
    ),
    OperationSpec(
        "set_default_payment_method", "Make a saved method the user's default for off-session charges.",
        effect=WRITE, capability="SupportsPaymentMethods",
        params=(_PAYMENT_METHOD_ID,),
        result={"type": "object", "properties": {"payment_method_id": {}, "is_default": {"type": "boolean"}}},
    ),
    OperationSpec(
        "charge_off_session", "Charge a saved payment method while the buyer is not present. Admin or system "
        "only.", effect=WRITE, capability="SupportsOffSessionCharge",
        params=(
            _USER_ID, _AMOUNT, _CURRENCY, _NAME,
            ParamSpec("idempotency_key", STRING, "Required: a retry with the same key never charges twice. "
                      "At most 200 characters.", required=True),
            ParamSpec("payment_method_id", STRING, "The saved method to charge. Default: the user's default.",
                      format="uuid"),
            _PAYMENT_META, _PROVIDER,
            ParamSpec("description", STRING, "Description of the charge.",
                      providers=("paddle", "paypal", "razorpay", "square", "stripe", _CONNECT)),
            ParamSpec("merchant_user_id", STRING, _MERCHANT_USER_ID.description, providers=(_CONNECT,)),
            ParamSpec("stripe_account_id", STRING, _STRIPE_ACCOUNT_ID.description, providers=(_CONNECT,)),
            ParamSpec("subscription_id", STRING, "The Paddle subscription to charge.", providers=("paddle",)),
        ),
        result=_result({
            "transaction_id": _ROW_ID,
            "status": {"type": "string", "description": "The transaction's payment_status: completed, failed, "
                       "requires_action or processing (the webhook settles it).", "examples": ["completed"]},
            "gateway_payment_id": {"type": ["string", "null"], "examples": ["pi_3Q..."]},
            "decline_code": {"type": "string", "description": "A failed charge: the gateway's reason."},
            "action_url": {"type": "string", "description": "requires_action: send the user here to confirm."},
        }, required=("transaction_id", "status")),
    ),
    OperationSpec(
        "list_providers", "The configured provider instances: name, type and what each supports.",
        result=_result({"providers": {"type": "array", "items": _result({
            "name": {"type": "string", "examples": ["main"]},
            "type": {"type": _NULLABLE_STRING, "description": "Null when the instance cannot load.",
                     "examples": ["stripe"]},
            "capabilities": {"type": "array", "items": {"type": "string"}, "examples": [["subscriptions"]]},
            "error": {"type": "string", "description": "Why the instance cannot load."},
        }, required=("name", "type", "capabilities"))}}, required=("providers",)),
    ),
    OperationSpec(
        "ensure_plan",
        "Find-or-create the provider's recurring plan that a subscription checkout charges as "
        "subscription_plan_id, and answer its id. The same key always resolves to the same plan, "
        "so running it again creates nothing. Admin or system only, and refused with 403 "
        "PLAN_CATALOG_DISABLED unless kirak.json sets payments.plan_catalog.",
        effect=WRITE, capability="SupportsPlanCatalog",
        params=(
            ParamSpec("key", STRING, "Durable identity of the plan at the provider; the same key "
                      "always resolves to the same plan. Include the amount, because a plan's "
                      "price cannot be edited at most providers: a new price is a new key.",
                      required=True),
            ParamSpec("name", STRING, "Display name buyers see.", required=True),
            ParamSpec("amount", INTEGER, "Amount per interval, in the currency's smallest unit.",
                      required=True),
            ParamSpec("currency", STRING, "ISO currency code.", required=True),
            ParamSpec("interval", STRING, "Billing interval: day, week, month or year.", required=True),
            ParamSpec("interval_count", INTEGER, "Intervals between charges. Default 1."),
            ParamSpec("product_key", STRING, "Identity of the object grouping one plan's prices, "
                      "where the provider splits them that way. Default: key.",
                      providers=("stripe",)),
            ParamSpec("metadata", OBJECT, "Provider metadata stored on the plan."),
            _PROVIDER,
        ),
        result=_result({
            "plan_id": {"type": "string", "description": "Charge it as subscription_plan_id.",
                        "examples": ["price_1Q..."]},
            "created": {"type": "boolean", "description": "False when the plan already existed."},
        }, required=("plan_id", "created")),
    ),
)

MODULE = ModuleSpec(
    name="payments",
    summary="Payments through named provider instances: checkout, webhooks with signature checks, "
            "refunds, subscriptions, saved payment methods, marketplace payouts.",
    manifest_section="payments",
    models_file="payments/payments_models.json",
    hook_model="payments",
    operations=OPERATIONS,
    provider_kinds=(
        ProviderKindSpec(
            name="",
            registry_kind="payments",
            manifest_path="payments",
            env_prefix="KIRAK_PAYMENT",
            providers=tuple(PROVIDERS.values()),
        ),
    ),
    api_notes=(
        "`\"provider\": \"<instance>\"` picks a configured provider instance; without it the "
        "default instance is used. `GET /providers` lists the instances and what each supports.",
        "Amounts are integers in the currency's smallest unit: 2999 is 29.99 USD.",
        "With `payments.require_auth` (default true) a signed-in caller acts only for their own "
        "`user_id`; admin and system act for anyone. Set to false, guests may still check out, "
        "but owner and admin operations keep their checks.",
        "`/webhook/{service}` is called by the payment provider, not by clients; `{service}` is "
        "the provider instance's name. `/connect/*` needs a `stripe_connect` instance.",
        "`ensure_plan` creates billable objects on the provider account, so it is off until "
        "`payments.plan_catalog` is true (default false).",
    ),
)
