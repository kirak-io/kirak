# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""SES and SNS requests, byte for byte against the boto3 calls the providers used to make,
with frozen time and fixed keys, and the same results and errors for the
same answers. Only what the HTTP library adds below the signer may differ.

botocore's side is frozen in tests/aws_fixtures/notifications.json.gz (tests/aws_frozen.py says how to
record it again); replaying it needs no botocore.
"""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from kirak.core import aws
from kirak.core.exceptions import KirakException
from kirak.notifications.services.aws_ses import AwsSesProvider
from kirak.notifications.services.aws_sns import AwsSnsProvider
from tests.aws_fake import mock_client
from tests.aws_frozen import Frozen

BOTOCORE = Frozen("notifications")

FROZEN = datetime(2026, 12, 4, 10, 0, 0)
ACCESS, SECRET = "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
REGION = "eu-west-2"
TRANSPORT = {"accept", "accept-encoding", "connection", "content-length", "host", "user-agent",
             "amz-sdk-invocation-id"}
RAW = "From: a@example.com\nTo: b@example.com\nSubject: Hi é\n\nbody + & = %\n"
SES_NS = 'xmlns="http://ses.amazonaws.com/doc/2010-12-01/"'
SNS_NS = 'xmlns="http://sns.amazonaws.com/doc/2010-03-31/"'
SES_SENT = (200, {}, f"<SendRawEmailResponse {SES_NS}><SendRawEmailResult><MessageId>m-1</MessageId>"
                     "</SendRawEmailResult><ResponseMetadata><RequestId>r</RequestId></ResponseMetadata>"
                     "</SendRawEmailResponse>")
SES_QUOTA = (200, {}, f"<GetSendQuotaResponse {SES_NS}><GetSendQuotaResult><Max24HourSend>50000.0</Max24HourSend>"
                      "<MaxSendRate>14.0</MaxSendRate><SentLast24Hours>12.0</SentLast24Hours></GetSendQuotaResult>"
                      "</GetSendQuotaResponse>")
SNS_SENT = (200, {}, f"<PublishResponse {SNS_NS}><PublishResult><MessageId>s-1</MessageId></PublishResult>"
                     "</PublishResponse>")
SNS_SANDBOX = (200, {}, f"<GetSMSSandboxAccountStatusResponse {SNS_NS}><GetSMSSandboxAccountStatusResult>"
                        "<IsInSandbox>true</IsInSandbox></GetSMSSandboxAccountStatusResult>"
                        "</GetSMSSandboxAccountStatusResponse>")


def _error(ns, code, message, status=400):
    return (status, {}, f"<ErrorResponse {ns}><Error><Type>Sender</Type><Code>{code}</Code>"
                        f"<Message>{message}</Message></Error><RequestId>r</RequestId></ErrorResponse>")


class _Raw:
    def __init__(self, body):
        self.body = body

    def stream(self, **_):
        yield self.body


def _strip(method, url, headers, body):
    headers = {k.lower(): (v.decode() if isinstance(v, bytes) else v) for k, v in headers.items()}
    body = body.encode() if isinstance(body, str) else bytes(body)  # botocore keeps the form as str
    return method, url, {k: v for k, v in headers.items() if k not in TRANSPORT}, body


def _botocore(service, call, answers):
    """botocore's side, as recorded (tests/aws_frozen.py)."""
    return BOTOCORE.value(lambda: _botocore_live(service, call, answers))


def _botocore_live(service, call, answers):
    import boto3
    from botocore.awsrequest import AWSResponse
    sent = []
    queue = list(answers)

    def before_send(request, **_):
        sent.append(_strip(request.method, request.url, dict(request.headers), request.body or b""))
        status, headers, text = queue.pop(0)
        return AWSResponse(request.url, status, headers, _Raw(text.encode()))

    with patch("botocore.auth.get_current_datetime", lambda *a, **k: FROZEN), \
            patch("botocore.signers.get_current_datetime", lambda *a, **k: FROZEN), \
            patch("botocore.endpoint.time.sleep", lambda _: None):
        client = boto3.client(service, region_name=REGION, aws_access_key_id=ACCESS, aws_secret_access_key=SECRET)
        client.meta.events.register("before-send", before_send)
        try:
            result = call(client)
        except Exception as e:  # noqa: BLE001 - compared by class name and text
            result = (type(e).__name__, str(e))
    return sent, result


async def _ours(provider, call, answers):
    mock = mock_client(provider.client, answers)

    async def no_sleep(_):
        return None

    with patch.object(aws, "_now", lambda: FROZEN.replace(tzinfo=timezone.utc)), patch.object(aws, "_sleep", no_sleep):
        try:
            result = await call(provider)
        except Exception as e:  # noqa: BLE001 - compared by class name and text
            result = (type(e).__name__, str(e))
    return [_strip(r.method, str(r.url), dict(r.headers), r.content) for r in mock.requests], result


def _same(ours, theirs):
    for o, t in zip(ours, theirs, strict=True):
        differ = {k: (o[2].get(k), t[2].get(k)) for k in set(o[2]) | set(t[2]) if o[2].get(k) != t[2].get(k)}
        assert not differ, (o[1], differ)
        assert o[3] == t[3], (o[3][:300], t[3][:300])
    assert len(ours) == len(theirs)


def _ses():
    return AwsSesProvider({"name": "mail", "aws_region": REGION, "access_key": ACCESS, "secret_key": SECRET})


def _sns():
    return AwsSnsProvider({"name": "sms", "aws_region": REGION, "access_key": ACCESS, "secret_key": SECRET})


SEND_CASES = {
    "sent": [SES_SENT],
    "rejected": [_error(SES_NS, "MessageRejected", "Email address is not verified.")],
    "throttled-out": [_error(SES_NS, "Throttling", "Rate exceeded")] * 3,
    "server-error-then-sent": [(500, {}, ""), SES_SENT],
}


@pytest.mark.parametrize("name", sorted(SEND_CASES))
async def test_ses_send_raw_email(name, aws_env):
    answers = SEND_CASES[name]
    theirs_sent, theirs = _botocore("ses", lambda c: c.send_raw_email(
        Source="a@example.com", Destinations=["b+x@example.com"], RawMessage={"Data": RAW}), answers)
    ours_sent, ours = await _ours(_ses(), lambda p: p.client.query(
        "SendRawEmail", "2010-12-01", [("Source", "a@example.com"), ("Destinations.member.1", "b+x@example.com"),
                                       ("RawMessage.Data", __import__("base64").b64encode(RAW.encode()).decode())]),
        answers)
    _same(ours_sent, theirs_sent)
    if isinstance(theirs, dict):
        assert ours.findtext("MessageId") == theirs["MessageId"]
    else:  # botocore raises its modeled subclass (MessageRejected), still a ClientError
        assert ours[1] == theirs[1]


async def test_ses_send_quota(aws_env):
    theirs_sent, theirs = _botocore("ses", lambda c: c.get_send_quota(), [SES_QUOTA])
    ours_sent, ours = await _ours(_ses(), lambda p: p._get_send_quota(), [SES_QUOTA])
    _same(ours_sent, theirs_sent)
    assert ours == {k: theirs[k] for k in ("Max24HourSend", "MaxSendRate", "SentLast24Hours")}


PUBLISH_CASES = {
    "sent": [SNS_SENT],
    "invalid": [_error(SNS_NS, "InvalidParameter", "Invalid parameter: PhoneNumber")],
    "throttled-out": [_error(SNS_NS, "Throttling", "Rate exceeded")] * 3,
}


@pytest.mark.parametrize("name", sorted(PUBLISH_CASES))
async def test_sns_publish(name, aws_env):
    answers = PUBLISH_CASES[name]
    theirs_sent, theirs = _botocore("sns", lambda c: c.publish(PhoneNumber="+15550100", Message="Code: 1 & 2"),
                                    answers)

    async def send(provider):
        try:
            return await provider.send("+15550100", "Code: 1 & 2")
        except KirakException as e:
            return ("reason", e.details["reason"])

    ours_sent, ours = await _ours(_sns(), send, answers)
    _same(ours_sent, theirs_sent)
    if isinstance(theirs, dict):
        assert ours["id"] == theirs["MessageId"]
    else:
        assert ours[1] == theirs[1]  # the SMS_ERROR reason is botocore's ClientError text


async def test_sns_sandbox_status(aws_env):
    theirs_sent, theirs = _botocore("sns", lambda c: c.get_sms_sandbox_account_status(), [SNS_SANDBOX])
    ours_sent, ours = await _ours(_sns(), lambda p: p._sandbox_status(), [SNS_SANDBOX])
    _same(ours_sent, theirs_sent)
    assert ours == {"IsInSandbox": theirs["IsInSandbox"]}


@pytest.mark.parametrize("field,args", [("Message", ("+15550100", None)), ("PhoneNumber", (None, "hi"))])
async def test_sns_none_is_refused_as_boto3_did(field, args, aws_env):
    _, theirs = _botocore("sns", lambda c: c.publish(PhoneNumber=args[0], Message=args[1]), [])
    with pytest.raises(KirakException) as ei:
        await _sns().send(*args)
    assert ei.value.details["reason"] == theirs[1]
