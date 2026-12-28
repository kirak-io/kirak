"""Phone numbers in E.164 form, and adding a proven phone number to an account."""
from unittest.mock import AsyncMock, patch

import pytest

from kirak.auth.operations.phone_link import _request_phone_link, _verify_phone_link
from kirak.auth.operations.request_otp import _request_otp
from kirak.auth.utils.otp import consume_code
from kirak.auth.utils.validation import phone_param
from kirak.core.exceptions import AuthenticationError, KirakException, ValidationError

PHONE = "+14155552671"
CALLER = {"user_id": 7, "role": "user"}


@pytest.fixture(autouse=True)
def _sends_not_counted(monkeypatch):
    monkeypatch.setattr("kirak.auth.utils.otp._count_send", AsyncMock())


class TestPhoneParam:
    @pytest.mark.parametrize("raw", [PHONE, "+1 415 555 2671", "+1 (415) 555-2671", " +1.415.555.2671 "])
    def test_separators_are_dropped(self, raw):
        assert phone_param({"phone_number": raw}) == PHONE

    @pytest.mark.parametrize("raw", ["4155552671", "+0155552671", "+1415", "+1415555267100000", "+1 415 abc 2671"])
    def test_not_international_format_is_a_400(self, raw):
        with pytest.raises(ValidationError, match="phone_number must be in international format"):
            phone_param({"phone_number": raw})

    def test_absent_is_empty(self):
        assert phone_param({}) == ""


class TestSignInCodes:
    async def test_request_otp_stores_the_normalized_number(self, mock_auth):
        store = AsyncMock(return_value=True)
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.store", store):
            await _request_otp(mock_auth, "auth", {"phone_number": "+1 (415) 555-2671"})
        assert store.await_args.args[0] == f"sign_in:-:{PHONE}"

    async def test_a_sign_in_code_matches_only_rows_without_a_user(self, mock_auth):
        mock_auth.kirak.fetch = AsyncMock(return_value={"statusCode": 200, "data": []})
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.consume", AsyncMock(return_value=False)):
            assert not await consume_code(mock_auth, "sms", PHONE, "123456", "sign_in")
        assert mock_auth.kirak.fetch.await_args.args[1]["user_id__is_null"] is True


class TestRequestPhoneLink:
    async def test_needs_a_signed_in_caller(self, mock_auth):
        with pytest.raises(AuthenticationError):
            await _request_phone_link(mock_auth, "auth", {"phone_number": PHONE})

    async def test_number_of_another_account_is_a_409(self, mock_auth):
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [{"id": 8}]})
        with pytest.raises(KirakException) as ei:
            await _request_phone_link(mock_auth, "auth", {"phone_number": PHONE, "_kirak_caller": CALLER})
        assert (ei.value.status_code, ei.value.code) == (409, "PHONE_IN_USE")

    async def test_code_is_stored_for_the_caller_and_texted(self, mock_auth):
        store = AsyncMock(return_value=True)
        mock_auth.notifications.send_sms = AsyncMock(return_value={})
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.store", store):
            result = await _request_phone_link(mock_auth, "auth", {"phone_number": "+1 415 555 2671",
                                                                   "_kirak_caller": CALLER})
        assert result["statusCode"] == 200
        assert store.await_args.args[0] == f"link_phone:7:{PHONE}"
        assert mock_auth.notifications.send_sms.await_args.args[0]["to"] == PHONE

    async def test_db_code_row_carries_the_user(self, mock_auth):
        mock_auth.kirak.create = AsyncMock(return_value={"statusCode": 200, "data": {"id": 1}})
        mock_auth.kirak.destroy = AsyncMock(return_value={"statusCode": 200, "data": {"deleted_count": 0}})
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.store", AsyncMock(return_value=False)):
            await _request_phone_link(mock_auth, "auth", {"phone_number": PHONE, "_kirak_caller": CALLER})
        data = mock_auth.kirak.create.await_args.args[1]
        assert (data["channel"], data["destination"], data["purpose"], data["user_id"]) == (
            "sms", PHONE, "link_phone", 7)


class TestVerifyPhoneLink:
    async def test_a_linked_number_is_audited(self, mock_auth, audit_events):
        mock_auth.kirak.update = AsyncMock(return_value={"statusCode": 200, "data": {"updated_count": 1}})
        with patch("kirak.auth.operations.phone_link.consume_code", AsyncMock(return_value=True)):
            await _verify_phone_link(mock_auth, "auth", {"phone_number": PHONE, "otp": "123456",
                                                         "_kirak_caller": CALLER})
        assert [(e["event_type"], e["actor_id"]) for e in audit_events] == [("auth.phone_linked", "7")]

    async def test_wrong_code_is_invalid_otp(self, mock_auth):
        with patch("kirak.auth.operations.phone_link.consume_code", AsyncMock(return_value=False)):
            with pytest.raises(AuthenticationError) as ei:
                await _verify_phone_link(mock_auth, "auth", {"phone_number": PHONE, "otp": "000000",
                                                             "_kirak_caller": CALLER})
        assert ei.value.code == "INVALID_OTP"

    async def test_code_is_checked_for_the_caller(self, mock_auth):
        consume = AsyncMock(return_value=True)
        mock_auth.kirak.update = AsyncMock(return_value={"statusCode": 200, "data": {"updated_count": 1}})
        with patch("kirak.auth.operations.phone_link.consume_code", consume):
            result = await _verify_phone_link(mock_auth, "auth", {"phone_number": "+1 415 555 2671", "otp": "123456",
                                                                  "_kirak_caller": CALLER})
        consume.assert_awaited_once_with(mock_auth, "sms", PHONE, "123456", "link_phone", user_id=7)
        update = mock_auth.kirak.update.await_args.args
        assert update[0] == "users" and update[1] == {"id": 7}
        assert update[2]["phone_number"] == PHONE
        assert result["data"] == {"user_id": 7, "phone_number": PHONE}

    async def test_number_taken_meanwhile_is_a_409_and_keeps_the_code(self, mock_auth):
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [{"id": 8}]})
        consume = AsyncMock(return_value=True)
        with patch("kirak.auth.operations.phone_link.consume_code", consume):
            with pytest.raises(KirakException) as ei:
                await _verify_phone_link(mock_auth, "auth", {"phone_number": PHONE, "otp": "123456",
                                                             "_kirak_caller": CALLER})
        assert ei.value.code == "PHONE_IN_USE"
        consume.assert_not_awaited()
