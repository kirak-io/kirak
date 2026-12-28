# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from kirak.catalog.specs import notifications as _specs
from kirak.core import aws, aws_credentials
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED
from kirak.core.provider_check import (
    CHECK_INCONCLUSIVE,
    PERMISSION_DENIED,
    TEST_MODE_KEY,
    CheckResult,
    aws_call,
    aws_error_kind,
    aws_http_status,
)

from ..providers.base import EmailProvider
from ..utils.http import failure
from typing import Any, Dict, List, Optional
import base64
import mimetypes
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
import os

# The 24-hour sending quota of an SES account in the sandbox.
SANDBOX_DAILY_QUOTA = 200
SES_VERSION = "2010-12-01"
# Modeled errors of SendRawEmail (botocore's SES model); none is retryable.
SEND_RAW_EMAIL_ERRORS = dict.fromkeys(("MessageRejected", "MailFromDomainNotVerifiedException",
                                       "ConfigurationSetDoesNotExist", "ConfigurationSetSendingPausedException",
                                       "AccountSendingPausedException"))


class AwsSesProvider(EmailProvider):
    """
    AWS SES email provider.

    Config keys: aws_region; access_key and secret_key are secrets read from env
    (optional: without them the AWS default credential chain finds the keys).
    """

    TYPE_NAME = "aws_ses"
    SECRET_FIELDS = _specs.AWS_SES.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        # A missing region used to stop the whole app at startup (boto3 refused the client).
        self._require('aws_region')
        if bool(config.get('access_key')) != bool(config.get('secret_key')):
            self._require('access_key', 'secret_key')  # both or neither; AWS would refuse it less clearly
        region = config.get('aws_region')
        aws.check_region(region)  # InvalidRegionError, as boto3.client raised it
        if config.get('access_key'):
            credentials = aws_credentials.static_credentials(config['access_key'], config['secret_key'])
        else:
            credentials = aws_credentials.credential_source(region)
        self.client = aws_credentials.make_client('ses', region, credentials)

    async def _get_send_quota(self) -> Dict[str, float]:
        result = await self.client.query("GetSendQuota", SES_VERSION, [])
        return {name: float(result.findtext(name)) for name in ("Max24HourSend", "MaxSendRate", "SentLast24Hours")
                if result.findtext(name) is not None}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the sending quota. A 24-hour quota of SANDBOX_DAILY_QUOTA or less is what SES
        gives an account still in the sandbox, where only verified addresses receive mail.
        A least-privilege IAM user may send but not read the quota: that is unverified, not
        failed."""
        quota, failure = await aws_call(self._get_send_quota, "SES", "the sending quota")
        if failure and failure.code == PERMISSION_DENIED:
            return CheckResult.unverified(
                CHECK_INCONCLUSIVE, "SES accepted the credentials, but they may not read the sending quota "
                                    "(ses:GetSendQuota), so sending and the sandbox cannot be checked",
                **failure.detail)
        if failure:
            return failure
        daily = quota.get("Max24HourSend", 0)
        if daily <= SANDBOX_DAILY_QUOTA:
            return CheckResult.warning(TEST_MODE_KEY, f"SES accepted the credentials, but the account looks like "
                                                      f"it is in the sandbox ({daily:g} emails a day): only "
                                                      "verified addresses receive mail", mode="test")
        return CheckResult.ok(f"SES accepted the credentials ({daily:g} emails a day)", mode="live")

    async def send(self,
                  to_email: str,
                  from_email: str,
                  subject: str,
                  html_body: str,
                  text_body: str,
                  attachments: Optional[List[str]] = None) -> Dict[str, Any]:
        """Send email using AWS SES with optional attachments"""
        try:
            # Create message container
            message = MIMEMultipart('mixed')
            message['Subject'] = subject
            message['From'] = from_email
            message['To'] = to_email

            # Create message alternative for both HTML and plain text
            msg_body = MIMEMultipart('alternative')

            # Add plain text and HTML parts
            part1 = MIMEText(text_body, 'plain')
            part2 = MIMEText(html_body, 'html')
            msg_body.attach(part1)
            msg_body.attach(part2)
            message.attach(msg_body)

            # Process attachments if any
            if attachments:
                for attachment_path in attachments:
                    if os.path.exists(attachment_path):
                        # Get the MIME type of the file
                        mime_type, _ = mimetypes.guess_type(attachment_path)
                        if mime_type is None:
                            mime_type = 'application/octet-stream'

                        with open(attachment_path, 'rb') as file:
                            part = MIMEApplication(file.read())
                            part.add_header(
                                'Content-Disposition',
                                'attachment',
                                filename=os.path.basename(attachment_path)
                            )
                            message.attach(part)

            # Send the raw message (a blob: base64 in the Query form, as botocore serialized it)
            aws.validate(aws.not_a_string("Source", from_email), aws.not_a_string("Destinations[0]", to_email))
            params = [("Source", from_email), ("Destinations.member.1", to_email),
                      ("RawMessage.Data", base64.b64encode(message.as_string().encode("utf-8")).decode())]
            result = await self.client.query("SendRawEmail", SES_VERSION, params, errors=SEND_RAW_EMAIL_ERRORS)

            return {
                "success": True,
                "message": "Email sent via AWS SES",
                "id": result.findtext("MessageId")
            }
        except aws.ClientError as e:
            code = e.response["Error"]["Code"]
            raise failure("AWS SES", "EMAIL_ERROR", aws_error_kind(code, aws_http_status(e)), str(e), provider_code=code) from e
        except aws.AwsError as e:
            raise failure("AWS SES", "EMAIL_ERROR", KIND_UNAVAILABLE, str(e)) from e
        except Exception as e:
            raise failure("AWS SES", "EMAIL_ERROR", KIND_UNEXPECTED, str(e)) from e
