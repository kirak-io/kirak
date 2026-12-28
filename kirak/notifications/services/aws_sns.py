# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Dict, Any

from kirak.catalog.specs import notifications as _specs
from kirak.core import aws, aws_credentials
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED
from kirak.core.provider_check import TEST_MODE_KEY, CheckResult, aws_call, aws_error_kind, aws_http_status

from ..providers.base import SMSProvider
from ..utils.http import failure

SNS_VERSION = "2010-03-31"
# Modeled errors (botocore's SNS model); none is retryable.
PUBLISH_ERRORS = dict.fromkeys((
    "InvalidParameter", "ParameterValueInvalid", "InternalError", "NotFound", "EndpointDisabled",
    "PlatformApplicationDisabled", "AuthorizationError", "KMSDisabled", "KMSInvalidState", "KMSNotFound",
    "KMSOptInRequired", "KMSThrottling", "KMSAccessDenied", "InvalidSecurity", "ValidationException"))
SANDBOX_STATUS_ERRORS = dict.fromkeys(("AuthorizationError", "InternalError", "Throttled"))


class AwsSnsProvider(SMSProvider):
    """
    AWS SNS SMS provider.

    Config keys: aws_region; access_key and secret_key are secrets read from env
    (optional: without them the AWS default credential chain finds the keys).
    """

    TYPE_NAME = "aws_sns"
    SECRET_FIELDS = _specs.AWS_SNS.secret_fields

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
        self.client = aws_credentials.make_client('sns', region, credentials)

    async def _sandbox_status(self) -> Dict[str, Any]:
        result = await self.client.query("GetSMSSandboxAccountStatus", SNS_VERSION, [], errors=SANDBOX_STATUS_ERRORS)
        value = result.findtext("IsInSandbox")
        return {} if value is None else {"IsInSandbox": value.strip().lower() == "true"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads whether the account's SMS is in the sandbox, where only verified numbers
        receive messages."""
        status, failure = await aws_call(self._sandbox_status, "SNS", "the SMS settings")
        if failure:
            return failure
        if status.get("IsInSandbox"):
            return CheckResult.warning(TEST_MODE_KEY, "SNS accepted the credentials, but SMS is in the sandbox: "
                                                      "only verified numbers receive messages", mode="test")
        return CheckResult.ok("SNS accepted the credentials; SMS is out of the sandbox", mode="live")

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        """Send SMS using AWS SNS"""
        try:
            aws.validate(aws.not_a_string("PhoneNumber", phone_number), aws.not_a_string("Message", message))
            result = await self.client.query("Publish", SNS_VERSION, [("PhoneNumber", phone_number), ("Message", message)],
                                             errors=PUBLISH_ERRORS)
            return {
                "success": True,
                "message": "SMS sent via AWS SNS",
                "id": result.findtext("MessageId")
            }
        except aws.ClientError as e:
            code = e.response["Error"]["Code"]
            raise failure("AWS SNS", "SMS_ERROR", aws_error_kind(code, aws_http_status(e)), str(e), provider_code=code) from e
        except aws.AwsError as e:
            raise failure("AWS SNS", "SMS_ERROR", KIND_UNAVAILABLE, str(e)) from e
        except Exception as e:
            raise failure("AWS SNS", "SMS_ERROR", KIND_UNEXPECTED, str(e)) from e
