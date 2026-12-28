# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The SES and SNS contract: what an app and AWS see from the
AWS notification providers, pinned on today's boto3 code so Kirak's own AWS client must give the
same. The providers talk to a local stand-in for AWS (tests/aws_fake.py) through
AWS_ENDPOINT_URL_SES / AWS_ENDPOINT_URL_SNS, which both implementations honour.
"""
import base64
import email
from email import policy

import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.notifications.services.aws_ses import AwsSesProvider
from kirak.notifications.services.aws_sns import AwsSnsProvider
from tests.aws_fake import (
    ACCESS_KEY,
    SECRET_KEY,
    SES_NS,
    SNS_NS,
    closed_port_url,
    query_error,
    ses_quota,
    ses_send_ok,
    sns_publish_ok,
    sns_sandbox,
)

REGION = "eu-west-2"
KEYS = {"access_key": ACCESS_KEY, "secret_key": SECRET_KEY}


def _ses(fake, **config):
    fake.env.setenv("AWS_ENDPOINT_URL_SES", fake.url)
    return AwsSesProvider({"aws_region": REGION, **KEYS, **config})


def _sns(fake, **config):
    fake.env.setenv("AWS_ENDPOINT_URL_SNS", fake.url)
    return AwsSnsProvider({"aws_region": REGION, **KEYS, **config})


class TestSesSend:
    async def test_the_request_and_the_result(self, fake_aws, tmp_path):
        attachment = tmp_path / "report.pdf"
        attachment.write_bytes(b"%PDF-1.4 test")
        fake_aws.reply(200, ses_send_ok("0102-msg-id"))
        result = await _ses(fake_aws).send("to@example.com", "from@example.com", "Hello", "<p>Hi</p>", "Hi",
                                           attachments=[str(attachment), str(tmp_path / "missing.txt")])
        assert result == {"success": True, "message": "Email sent via AWS SES", "id": "0102-msg-id"}
        (r,) = fake_aws.received
        assert (r.method, r.path, r.signature_ok) == ("POST", "/", True)
        assert (r.access_key, r.region, r.service) == (ACCESS_KEY, REGION, "ses")
        assert r.headers["content-type"] == "application/x-www-form-urlencoded; charset=utf-8"
        params = r.params
        assert {k: params[k] for k in ("Action", "Version", "Source", "Destinations.member.1")} == {
            "Action": "SendRawEmail", "Version": "2010-12-01", "Source": "from@example.com",
            "Destinations.member.1": "to@example.com"}
        message = email.message_from_bytes(base64.b64decode(params["RawMessage.Data"]), policy=policy.default)
        assert (message["Subject"], message["From"], message["To"]) == ("Hello", "from@example.com", "to@example.com")
        assert message.get_content_type() == "multipart/mixed"
        parts = [p.get_content_type() for p in message.walk()]
        assert parts == ["multipart/mixed", "multipart/alternative", "text/plain", "text/html", "application/octet-stream"]
        files = [p.get_filename() for p in message.walk() if p.get_filename()]
        assert files == ["report.pdf"]  # a missing file is skipped

    @pytest.mark.parametrize("status,code,message,kind,http", [
        (400, "MessageRejected", "Email address is not verified.", "rejected", 400),
        (400, "InvalidParameterValue", "Missing final '@domain'", "rejected", 400),
        (403, "InvalidClientTokenId", "The security token included in the request is invalid.", "unavailable", 502),
        (403, "SignatureDoesNotMatch", "The request signature we calculated does not match", "unavailable", 502),
        (403, "AccessDenied", "User is not authorized to perform ses:SendRawEmail", "unavailable", 502),
    ])
    async def test_an_aws_error(self, fake_aws, status, code, message, kind, http):
        fake_aws.reply(status, query_error(SES_NS, code, message))
        with pytest.raises(KirakException) as ei:
            await _ses(fake_aws).send("to@example.com", "from@example.com", "s", "<p>h</p>", "t")
        assert (ei.value.code, ei.value.status_code) == ("EMAIL_ERROR", http)
        assert ei.value.details == {
            "kind": kind, "provider_code": code,
            "reason": f"An error occurred ({code}) when calling the SendRawEmail operation: {message}"}
        assert len(fake_aws.received) == 1

    async def test_throttling_is_retried_and_named_in_the_reason(self, fake_aws):
        for _ in range(3):
            fake_aws.reply(400, query_error(SES_NS, "Throttling", "Maximum sending rate exceeded."))
        with pytest.raises(KirakException) as ei:
            await _ses(fake_aws).send("to@example.com", "from@example.com", "s", "<p>h</p>", "t")
        assert len(fake_aws.received) == 3
        assert (ei.value.code, ei.value.status_code) == ("EMAIL_ERROR", 502)
        assert ei.value.details == {
            "kind": "unavailable", "provider_code": "Throttling",
            "reason": "An error occurred (Throttling) when calling the SendRawEmail operation "
                      "(reached max retries: 2): Maximum sending rate exceeded."}

    async def test_a_server_error_then_success_sends_twice(self, fake_aws):
        fake_aws.reply(500, query_error(SES_NS, "InternalFailure", "x", "Receiver"))
        fake_aws.reply(200, ses_send_ok("id-2"))
        result = await _ses(fake_aws).send("to@example.com", "from@example.com", "s", "<p>h</p>", "t")
        assert result["id"] == "id-2"
        assert len(fake_aws.received) == 2  # a POST is retried, as botocore retries every operation

    async def test_unreachable(self, aws_env):
        url = closed_port_url()
        aws_env.setenv("AWS_ENDPOINT_URL_SES", url)
        with pytest.raises(KirakException) as ei:
            await AwsSesProvider({"aws_region": REGION, **KEYS}).send("t@example.com", "f@example.com", "s", "h", "t")
        assert (ei.value.code, ei.value.status_code) == ("EMAIL_ERROR", 502)
        assert ei.value.details == {"kind": "unavailable", "reason": f'Could not connect to the endpoint URL: "{url}/"'}

    async def test_no_credentials(self, fake_aws):
        with pytest.raises(KirakException) as ei:
            await _ses(fake_aws, access_key=None, secret_key=None).send("t@example.com", "f@example.com", "s", "h", "t")
        assert ei.value.details == {"kind": "unavailable", "reason": "Unable to locate credentials"}
        assert fake_aws.received == []

    async def test_keys_from_the_environment(self, fake_aws):
        fake_aws.env.setenv("AWS_ACCESS_KEY_ID", "AKIDFROMENV")
        fake_aws.env.setenv("AWS_SECRET_ACCESS_KEY", SECRET_KEY)
        fake_aws.reply(200, ses_send_ok("id"))
        await _ses(fake_aws, access_key=None, secret_key=None).send("t@example.com", "f@example.com", "s", "h", "t")
        assert (fake_aws.received[0].access_key, fake_aws.received[0].signature_ok) == ("AKIDFROMENV", True)


class TestSesCheck:
    @pytest.mark.parametrize("daily,status,message", [
        (200.0, pc.WARNING, "SES accepted the credentials, but the account looks like it is in the sandbox "
                            "(200 emails a day): only verified addresses receive mail"),
        (50000.0, pc.OK, "SES accepted the credentials (50000 emails a day)"),
    ])
    async def test_quota(self, fake_aws, daily, status, message):
        fake_aws.reply(200, ses_quota(daily))
        result = await _ses(fake_aws).check()
        assert (result.status, result.message) == (status, message)
        (r,) = fake_aws.received
        assert r.params == {"Action": "GetSendQuota", "Version": "2010-12-01"} and r.signature_ok

    async def test_a_key_that_may_not_read_the_quota_is_unverified(self, fake_aws):
        fake_aws.reply(403, query_error(SES_NS, "AccessDenied", "not authorized"))
        result = await _ses(fake_aws).check()
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)
        assert result.detail == {"provider_code": "AccessDenied"}

    async def test_refused_credentials(self, fake_aws):
        fake_aws.reply(403, query_error(SES_NS, "InvalidClientTokenId", "invalid"))
        result = await _ses(fake_aws).check()
        assert (result.code, result.message) == (pc.CREDENTIALS_INVALID, "SES rejected the credentials (InvalidClientTokenId)")

    def test_a_region_is_required(self, aws_env):
        with pytest.raises(ConfigurationError, match="aws_region"):
            AwsSesProvider({**KEYS})


class TestSns:
    async def test_publish(self, fake_aws):
        fake_aws.reply(200, sns_publish_ok("sns-msg-1"))
        result = await _sns(fake_aws).send("+15555550100", "Your code is 123456")
        assert result == {"success": True, "message": "SMS sent via AWS SNS", "id": "sns-msg-1"}
        (r,) = fake_aws.received
        assert (r.method, r.path, r.signature_ok, r.service, r.region) == ("POST", "/", True, "sns", REGION)
        assert r.params == {"Action": "Publish", "Version": "2010-03-31", "PhoneNumber": "+15555550100",
                            "Message": "Your code is 123456"}

    async def test_an_aws_error(self, fake_aws):
        fake_aws.reply(400, query_error(SNS_NS, "InvalidParameter", "Invalid parameter: PhoneNumber"))
        with pytest.raises(KirakException) as ei:
            await _sns(fake_aws).send("+1", "hi")
        assert (ei.value.code, ei.value.status_code) == ("SMS_ERROR", 400)
        assert ei.value.details == {
            "kind": "rejected", "provider_code": "InvalidParameter",
            "reason": "An error occurred (InvalidParameter) when calling the Publish operation: "
                      "Invalid parameter: PhoneNumber"}

    @pytest.mark.parametrize("sandbox,status,message", [
        (True, pc.WARNING, "SNS accepted the credentials, but SMS is in the sandbox: only verified numbers "
                           "receive messages"),
        (False, pc.OK, "SNS accepted the credentials; SMS is out of the sandbox"),
    ])
    async def test_check(self, fake_aws, sandbox, status, message):
        fake_aws.reply(200, sns_sandbox(sandbox))
        result = await _sns(fake_aws).check()
        assert (result.status, result.message) == (status, message)
        assert fake_aws.received[0].params == {"Action": "GetSMSSandboxAccountStatus", "Version": "2010-03-31"}

    async def test_check_unreachable(self, aws_env):
        url = closed_port_url()
        aws_env.setenv("AWS_ENDPOINT_URL_SNS", url)
        result = await AwsSnsProvider({"aws_region": REGION, **KEYS}).check()
        assert (result.code, result.message) == (
            pc.PROVIDER_UNREACHABLE, f'Could not reach SNS: Could not connect to the endpoint URL: "{url}/"')
