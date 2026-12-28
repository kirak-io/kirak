# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from enum import Enum

DEFAULT_SUCCESS_URL = "/payment/success"
DEFAULT_CANCEL_URL = "/payment/cancel"
DEFAULT_CONNECT_REFRESH_URL = "/connect/onboard/refresh"
DEFAULT_CONNECT_RETURN_URL = "/connect/onboard/return"
# The settings a gateway sends a browser to. A gateway resolves a URL from its own site, so the
# payments module prefixes a path among them with base_url.
RETURN_URL_SETTINGS = ("success_url", "cancel_url", "refresh_url", "return_url")
# Several providers carry their own copy of this tuple.
ABSOLUTE_URL_PREFIXES = ("https://", "http://")


class PaymentType(str, Enum):
    ONE_TIME = "one_time"
    SUBSCRIPTION = "subscription"


# transactions.transaction_type of a charge made with a saved method, no customer present.
OFF_SESSION_TYPE = "off_session"
# transactions.payment_status when the bank asks the customer to authenticate (3DS/SCA).
REQUIRES_ACTION = "requires_action"
# Gateway metadata flag marking a payment Kirak started off-session.
OFF_SESSION_METADATA_KEY = "kirak_off_session"
# Error code when a concurrent off-session charge with the same idempotency_key saved
# its transaction first.
IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
# Gateway reads (verify, lookups) run while a customer or a webhook waits: one retry, and
# a longer Retry-After fails fast as "unavailable" (outcome unknown) instead of stalling.
# Charges are POSTs, which core/http never retries.
GATEWAY_RETRY = {"max_retries": 1, "max_wait": 2.0}


# payments_subscriptions.status, and the "status" of every subscription operation's result: the same
# set on every provider, named as Stripe names them. Each provider maps its gateway's statuses onto
# these (PaymentProvider.SUBSCRIPTION_STATUS_MAP); a status outside the set is never stored.
SUBSCRIPTION_INCOMPLETE = "incomplete"  # started, the first payment or approval not done yet
SUBSCRIPTION_TRIALING = "trialing"      # in place, the first charge comes later
SUBSCRIPTION_ACTIVE = "active"          # renewing (also with a cancel scheduled: cancel_at_period_end)
SUBSCRIPTION_PAST_DUE = "past_due"      # a renewal failed, the gateway is retrying it
SUBSCRIPTION_UNPAID = "unpaid"          # the retries ran out; the subscription stays until it is paid or canceled
SUBSCRIPTION_PAUSED = "paused"          # billing paused by pause_subscription (or the provider's portal)
SUBSCRIPTION_CANCELED = "canceled"      # ended: canceled, expired or completed; final
SUBSCRIPTION_STATUSES = frozenset({
    SUBSCRIPTION_INCOMPLETE, SUBSCRIPTION_TRIALING, SUBSCRIPTION_ACTIVE, SUBSCRIPTION_PAST_DUE,
    SUBSCRIPTION_UNPAID, SUBSCRIPTION_PAUSED, SUBSCRIPTION_CANCELED,
})

# The "status" of a dispute (get_dispute, submit_dispute_evidence) and the "dispute_status" of a
# dispute webhook: the same set on every provider, Stripe's names. The gateway's own status is kept
# next to it (gateway_status / gateway_dispute_status).
DISPUTE_NEEDS_RESPONSE = "needs_response"  # open: evidence or an answer is due
DISPUTE_UNDER_REVIEW = "under_review"      # answered (or contested); the bank or gateway decides
DISPUTE_WON = "won"                        # decided for the merchant
DISPUTE_LOST = "lost"                      # decided for the buyer, or accepted
DISPUTE_CLOSED = "closed"                  # ended without a decision (an inquiry closed, withdrawn)
DISPUTE_STATUSES = frozenset({
    DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW, DISPUTE_WON, DISPUTE_LOST, DISPUTE_CLOSED,
})
