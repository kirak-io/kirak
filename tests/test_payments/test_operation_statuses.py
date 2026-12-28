"""verify_payment, refund_payment and the dispute operations answer with Kirak's statuses on every
provider; the gateway's own status is kept next to it (gateway_status)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.payments.operations.capabilities import _with_dispute_status
from kirak.payments.operations.refund_payment import _with_refund_status
from kirak.payments.operations.verify_payment import _with_row
from kirak.payments.services.airwallex import AirwallexProvider
from kirak.payments.services.flutterwave import FlutterwaveProvider
from kirak.payments.services.paypal import PayPalProvider
from kirak.payments.services.paystack import PaystackProvider
from kirak.payments.services.razorpay import RazorpayProvider
from kirak.payments.services.square import SquareProvider
from kirak.payments.services.stripe import StripeProvider
from kirak.payments.utils.constants import DISPUTE_STATUSES


def _bare(cls, recorded=False):
    provider = cls.__new__(cls)
    provider.payments = None
    provider._refund_recorded = AsyncMock(return_value=recorded)
    return provider


ROW = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "payment_status": "completed", "amount": 2999, "currency": "USD"}


class TestVerify:
    def test_a_gateway_status_is_kept_next_to_the_rows(self):
        data = _with_row({"data": {"status": "succeeded"}}, ROW)["data"]
        assert (data["status"], data["gateway_status"]) == ("completed", "succeeded")

    def test_a_provider_that_answers_with_the_rows_status_adds_nothing(self):
        assert "gateway_status" not in _with_row({"data": {"status": "completed"}}, ROW)["data"]

    def test_no_row_is_a_null_status(self):
        data = _with_row({"data": {"status": "captured"}}, None)["data"]
        assert (data["status"], data["gateway_status"]) == (None, "captured")

    @pytest.mark.parametrize("row", [ROW, None], ids=["row", "no row"])
    def test_the_answer_matches_the_declared_result(self, row):
        from jsonschema import Draft7Validator

        from kirak.catalog.assemble import find_operation

        data = _with_row({"data": {"status": "succeeded", "payment_intent": {"id": "pi_1"}}}, row)["data"]
        Draft7Validator(find_operation("payments.verify_payment").result).validate(data)


@pytest.mark.parametrize("cls, gateway, status", [
    (StripeProvider, "succeeded", "succeeded"),
    (StripeProvider, "pending", "requested"),
    (StripeProvider, "canceled", "failed"),
    (RazorpayProvider, "processed", "succeeded"),
    (SquareProvider, "PENDING", "requested"),
    (SquareProvider, "REJECTED", "failed"),
    (PayPalProvider, "COMPLETED", "succeeded"),
    (PaystackProvider, "pending", "requested"),
    (AirwallexProvider, "RECEIVED", "requested"),
    (AirwallexProvider, "ACCEPTED", "succeeded"),
], ids=lambda value: getattr(value, "__name__", str(value)))
async def test_a_refund_status_is_kirak_s(cls, gateway, status):
    result = {"data": {"refund_id": "re_1", "status": gateway}}
    await _with_refund_status(_bare(cls), result)
    assert (result["data"]["status"], result["data"]["gateway_status"]) == (status, gateway)


async def test_a_recorded_refund_succeeded_whatever_the_gateway_said():
    result = {"data": {"refund_id": "re_1", "status": "pending"}}
    await _with_refund_status(_bare(StripeProvider, recorded=True), result)
    assert result["data"]["status"] == "succeeded"


@pytest.mark.parametrize("cls, gateway, status", [
    (StripeProvider, "warning_needs_response", "needs_response"),
    (StripeProvider, "under_review", "under_review"),
    (StripeProvider, "lost", "lost"),
    (PayPalProvider, "WAITING_FOR_SELLER_RESPONSE", "needs_response"),
    (PayPalProvider, "RESOLVED", "closed"),
    (PaystackProvider, "awaiting-merchant-feedback", "needs_response"),
    (SquareProvider, "EVIDENCE_REQUIRED", "needs_response"),
    (SquareProvider, "ACCEPTED", "lost"),
    (RazorpayProvider, "open", "needs_response"),
    (AirwallexProvider, "REQUIRES_RESPONSE", "needs_response"),
    (FlutterwaveProvider, "initiated", "needs_response"),
    (FlutterwaveProvider, "won", "won"),
], ids=lambda value: getattr(value, "__name__", str(value)))
def test_a_dispute_status_is_kirak_s(cls, gateway, status):
    data = _with_dispute_status(_bare(cls), {"data": {"dispute_id": "dp_1", "status": gateway}})["data"]
    assert (data["status"], data["gateway_status"]) == (status, gateway)


def test_an_unknown_dispute_status_is_null_and_kept():
    data = _with_dispute_status(_bare(StripeProvider), {"data": {"status": "something_new"}})["data"]
    assert (data["status"], data["gateway_status"]) == (None, "something_new")


@pytest.mark.parametrize("cls", [StripeProvider, PayPalProvider, PaystackProvider, SquareProvider, RazorpayProvider,
                                 AirwallexProvider, FlutterwaveProvider], ids=lambda cls: cls.__name__)
def test_every_mapped_dispute_status_is_a_kirak_status(cls):
    assert set(cls.DISPUTE_STATUS_MAP.values()) <= DISPUTE_STATUSES


async def test_a_dispute_webhook_reports_kirak_s_status():
    from kirak.payments.operations.webhook import _webhook

    provider = _bare(StripeProvider)
    provider.handle_webhook = AsyncMock(return_value={"data": {
        "event_type": "charge.dispute.created", "dispute_id": "dp_1", "dispute_status": "warning_needs_response"}})
    payments = SimpleNamespace(_get_provider=lambda _name: provider, _logger=MagicMock())
    result = await _webhook(payments, "payments", {"provider": "stripe", "payload": b"{}", "signature": "s"})
    data = result["data"]
    assert (data["dispute_status"], data["gateway_dispute_status"], data["event"]) == (
        "needs_response", "warning_needs_response", "dispute_created")
