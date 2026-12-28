# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Credential checks: a provider instance tells whether the config it was built with works.

The caller builds the provider from explicit config (its kirak.json settings plus its
secrets, by field name) and asks it; nothing is read from .env, kirak.json or os.environ:

    provider = cls({**settings, **secrets, "name": "main"}, None)
    result = await provider.check(live=True)

    check()                          ProviderCheckMixin; providers do not override it
      |- _check_offline()            no network: formats, test-mode keys
      |                              a failure stops here
      |- _check_live()               the cheapest read-only call, under the timeout
      |                              (skipped with live=False)
      '- scrub                       no secret value leaves in the result

A live check never bills, sends, creates or changes anything; write=True (storage) is
the only exception. Core ships the check of every built-in provider, not a runner:
choosing what to check and acting on the results is the caller's job.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional, Tuple

import httpx

from kirak.core import http as outbound
from kirak.core.http import KIND_REJECTED, KIND_UNAVAILABLE

# Statuses
OK = "ok"                    # verified working
WARNING = "warning"          # works, but needs attention (e.g. a test-mode key)
UNVERIFIED = "unverified"    # nothing wrong found, but it could not be proven
FAILED = "failed"            # proven not to work

# Where the result was decided
OFFLINE = "offline"
LIVE = "live"

DEFAULT_CHECK_TIMEOUT = 10.0

# Codes (documented in docs/reference/problem-codes.md through kirak/core/problem_codes.py)
CREDENTIALS_MISSING = "credentials_missing"
CREDENTIALS_MALFORMED = "credentials_malformed"
CREDENTIALS_INVALID = "credentials_invalid"
PERMISSION_DENIED = "permission_denied"
RESOURCE_NOT_FOUND = "resource_not_found"
REDIRECT_URI_MISMATCH = "redirect_uri_mismatch"
PROVIDER_UNREACHABLE = "provider_unreachable"
PROVIDER_TIMEOUT = "provider_timeout"
TEST_MODE_KEY = "test_mode_key"
CHECK_NOT_SUPPORTED = "check_not_supported"
CHECK_INCONCLUSIVE = "check_inconclusive"

# A secret shorter than this is not searched for in results: it would match ordinary text.
_MIN_SCRUB_LENGTH = 4
_SCRUBBED = "***"
# "scheme://user:password@host" -> "scheme://***@host"
_URL_USERINFO = re.compile(r"(?<=://)[^/@\s]+@")
# A provider's error code is kept only when it looks like an identifier, never free text.
_ERROR_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check. message and detail never carry a secret value."""

    status: str
    message: str
    code: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)
    layer: str = LIVE

    @property
    def passed(self) -> bool:
        """True for ok and warning: the credentials work."""
        return self.status in (OK, WARNING)

    @classmethod
    def ok(cls, message: str, layer: str = LIVE, **detail: Any) -> CheckResult:
        return cls(OK, message, None, detail, layer)

    @classmethod
    def warning(cls, code: str, message: str, layer: str = LIVE, **detail: Any) -> CheckResult:
        return cls(WARNING, message, code, detail, layer)

    @classmethod
    def unverified(cls, code: str, message: str, layer: str = LIVE, **detail: Any) -> CheckResult:
        return cls(UNVERIFIED, message, code, detail, layer)

    @classmethod
    def failed(cls, code: str, message: str, layer: str = LIVE, **detail: Any) -> CheckResult:
        return cls(FAILED, message, code, detail, layer)


class ProviderCheckMixin:
    """
    Gives a provider base class check(). A provider implements _check_live(), and
    _check_offline() when it has something to check without the network.

    A constructor that refuses the config (ConfigurationError from _require) happens
    before check() can run; callers report it as failed / credentials_missing.
    """

    SECRET_FIELDS: tuple = ()
    config: Dict[str, Any]

    async def check(
        self, *, live: bool = True, write: bool = False, timeout: float = DEFAULT_CHECK_TIMEOUT,
    ) -> CheckResult:
        """
        Whether this instance's credentials and settings work.

        live=False runs only the checks that need no network. write=True lets a storage
        provider write and delete one small object; other providers ignore it. timeout is
        in seconds and bounds the live check as a whole.
        """
        return self._scrub(await self._run_check(live, write, timeout))

    def _check_offline(self) -> Optional[CheckResult]:
        """Checks without the network. None means nothing is wrong; a warning is kept and
        reported if the live check passes; a failure stops the check."""
        return None

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """The cheapest read-only call that proves the credentials. Network failures and
        timeouts may propagate: check() reports them."""
        return CheckResult.unverified(CHECK_NOT_SUPPORTED, f"{type(self).__name__} has no credential check")

    def _supports_check(self) -> bool:
        return type(self)._check_live is not ProviderCheckMixin._check_live

    async def _run_check(self, live: bool, write: bool, timeout: float) -> CheckResult:
        if not self._supports_check():
            return await self._check_live(write=write, timeout=timeout)
        offline = self._check_offline()
        if offline is not None and not offline.passed:
            return offline
        if not live:
            return offline or CheckResult.ok("No problem found without the network", layer=OFFLINE)
        result = await guarded_live(self._check_live(write=write, timeout=timeout), timeout)
        if offline is None or result.status != OK:
            return result
        if offline.status == OK:  # keeps its detail, e.g. {"mode": "live"}
            return replace(result, detail={**result.detail, **offline.detail})
        # A passing live check keeps the offline warning (e.g. a test-mode key).
        return replace(offline, message=f"{result.message}; {offline.message}",
                       detail={**result.detail, **offline.detail}, layer=LIVE)

    @staticmethod
    def _mode_result(test: bool, what: str) -> CheckResult:
        """The offline result for a key or environment that is in test or live mode. Test mode
        is a warning, so a deploy does not ship a sandbox key by mistake. what names it, e.g.
        "secret_key" or "environment 'sandbox'"."""
        if test:
            return CheckResult.warning(TEST_MODE_KEY, f"{what}: test mode", layer=OFFLINE, mode="test")
        return CheckResult.ok(f"{what}: live mode", layer=OFFLINE, mode="live")

    def _scrub(self, result: CheckResult) -> CheckResult:
        config = getattr(self, "config", None) or {}
        return scrub_result(result, (config[f] for f in self.SECRET_FIELDS if config.get(f)))


async def guarded_live(check: Awaitable[CheckResult], timeout: float) -> CheckResult:
    """Run a live check under the timeout. A timeout, a network failure or any other error
    becomes a result: a check always returns one."""
    try:
        return await asyncio.wait_for(check, timeout)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return CheckResult.failed(PROVIDER_TIMEOUT, f"No answer within {timeout:g} s")
    except (httpx.TransportError, OSError) as exc:
        return CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not connect: {_describe(exc)}")
    except Exception as exc:  # reported, not raised: a check must always return a result
        return CheckResult.unverified(CHECK_INCONCLUSIVE, f"The check raised {_describe(exc)}")


def scrub_result(result: CheckResult, secret_values: Iterable[Any]) -> CheckResult:
    """result with every secret value and URL password masked in its message and detail."""
    secrets = [str(v) for v in secret_values if v and len(str(v)) >= _MIN_SCRUB_LENGTH]
    return replace(
        result,
        message=scrub_text(result.message, secrets),
        detail={k: _scrub_value(v, secrets) for k, v in result.detail.items()},
    )


def scrub_text(text: str, secrets: Iterable[str]) -> str:
    """text with every secret value and every URL's user:password@ part masked."""
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, _SCRUBBED)
    return _URL_USERINFO.sub(_SCRUBBED + "@", text)


def _scrub_value(value: Any, secrets: Iterable[str]) -> Any:
    if isinstance(value, str):
        return scrub_text(value, secrets)
    if isinstance(value, (list, tuple)):
        return [_scrub_value(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v, secrets) for k, v in value.items()}
    return value


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# ---------------------------------------------------------------------------
# Helpers for the checks of HTTP and AWS providers
# ---------------------------------------------------------------------------

async def http_get(url: str, *, timeout: float, headers: Optional[Dict[str, str]] = None,
                   params: Optional[Dict[str, Any]] = None,
                   auth: Optional[Tuple[str, str]] = None) -> httpx.Response:
    """One GET, no retries: a check reports the first answer."""
    return await http_request("GET", url, timeout=timeout, headers=headers, params=params, auth=auth)


async def http_request(method: str, url: str, *, timeout: float, headers: Optional[Dict[str, str]] = None,
                       params: Optional[Dict[str, Any]] = None, data: Optional[Dict[str, Any]] = None,
                       json: Optional[Any] = None, auth: Optional[Tuple[str, str]] = None) -> httpx.Response:
    """One request, no retries. For checks that must POST, e.g. to obtain an OAuth token
    (which proves the client credentials and changes nothing)."""
    async with outbound.client(timeout=timeout, allowed_hosts=[httpx.URL(url).host]) as client:
        return await client.request(method, url, headers=headers, params=params, data=data, json=json, auth=auth)


def http_failure(response: httpx.Response, label: str, *, resource: bool = True) -> CheckResult:
    """The result for a non-2xx answer: 401 invalid credentials, 403 permission denied,
    404 not found, anything else inconclusive. resource=False: the request named no
    configured resource (an account or balance endpoint), so a 404 is inconclusive."""
    status = response.status_code
    detail: Dict[str, Any] = {"provider_status": status}
    provider_code = provider_error_code(response)
    if provider_code:
        detail["provider_code"] = provider_code
    if status == 401:
        return CheckResult.failed(CREDENTIALS_INVALID, f"{label} rejected the credentials (HTTP 401)", **detail)
    if status == 403:
        return CheckResult.failed(PERMISSION_DENIED, f"{label} refused access (HTTP 403)", **detail)
    if status == 404 and resource:
        return CheckResult.failed(RESOURCE_NOT_FOUND, f"{label} answered HTTP 404", **detail)
    return CheckResult.unverified(CHECK_INCONCLUSIVE, f"{label} answered HTTP {status}", **detail)


def provider_error_code(response: httpx.Response) -> Optional[str]:
    """The provider's own error identifier from a JSON error body, e.g. "invalid_api_key".
    Free text is never returned: a provider may echo part of a key in its message."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    candidates = [body.get("code")]
    if isinstance(error, dict):
        candidates = [error.get("status"), error.get("code"), error.get("type")] + candidates
    elif isinstance(error, str):
        candidates.insert(0, error)
    for candidate in candidates:
        if isinstance(candidate, (str, int)) and _ERROR_CODE.match(str(candidate)):
            return str(candidate)
    return None


# AWS error codes (ClientError "Code") by what they mean for a credential check.
_AWS_INVALID = frozenset({
    "InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidClientTokenId", "UnrecognizedClientException",
    "InvalidSignatureException", "ExpiredToken", "ExpiredTokenException", "InvalidToken", "AuthFailure",
})
_AWS_DENIED = frozenset({"AccessDenied", "AccessDeniedException", "403", "Forbidden", "AllAccessDisabled"})
_AWS_NOT_FOUND = frozenset({"NoSuchBucket", "NotFoundException", "ResourceNotFoundException", "404", "NotFound"})
# AWS is overloaded or failed: the outcome of the call is unknown, not the caller's fault.
_AWS_UNAVAILABLE = frozenset({
    "Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded", "SlowDown",
    "ServiceUnavailable", "InternalFailure", "InternalError", "NoSuchBucket",
})


def aws_error_kind(code: str, status: Optional[int] = None) -> str:
    """The error kind (kirak.core.http) of a failed AWS call by its error code and HTTP status: refused
    credentials, throttling, an AWS failure or a missing bucket (configuration) is unavailable; anything
    else is the caller's request. Any 5xx is AWS's failure, since services name it differently
    (S3 InternalError, S3 Vectors InternalServerException)."""
    if code in _AWS_INVALID or code in _AWS_DENIED or code in _AWS_UNAVAILABLE:
        return KIND_UNAVAILABLE
    if status is not None and status >= 500:
        return KIND_UNAVAILABLE
    return KIND_REJECTED


def aws_http_status(exc: Any) -> Optional[int]:
    """The HTTP status of an AWS ClientError, as its response metadata records it."""
    return exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")


async def aws_call(call: Callable[[], Awaitable[Any]], label: str, what: str) -> Tuple[Any, Optional[CheckResult]]:
    """Run one call of Kirak's AWS client: (its response, None), or (None, the failed result).
    what names the resource the call needs, e.g. "bucket 'assets'"."""
    from kirak.core import aws

    try:
        return await call(), None
    except aws.ClientError as exc:
        return None, aws_error_result(exc.response.get("Error", {}).get("Code", ""), label, what)
    except aws.NoCredentialsError:
        return None, CheckResult.failed(CREDENTIALS_MISSING,
                                        "No access key set, and the AWS default credential chain found none")
    except (aws.ConnectTimeoutError, aws.ReadTimeoutError):
        return None, CheckResult.failed(PROVIDER_TIMEOUT, f"{label} did not answer in time")
    except aws.EndpointConnectionError as exc:
        return None, CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not reach {label}: {exc}")


def aws_error_result(code: str, label: str, what: str) -> CheckResult:
    """The result for an AWS error code (an AWS ClientError's "Code"). what names the
    resource the call needed, e.g. "bucket 'assets'"."""
    if code in _AWS_INVALID:
        return CheckResult.failed(CREDENTIALS_INVALID, f"{label} rejected the credentials ({code})", provider_code=code)
    if code in _AWS_DENIED:
        return CheckResult.failed(PERMISSION_DENIED, f"{label} refused access to {what} ({code})", provider_code=code)
    if code in _AWS_NOT_FOUND:
        return CheckResult.failed(RESOURCE_NOT_FOUND, f"{label}: {what} does not exist ({code})", provider_code=code)
    return CheckResult.unverified(CHECK_INCONCLUSIVE, f"{label} answered {code}", provider_code=code)


async def gcs_call(call: Callable[[], Any], label: str, what: str) -> Tuple[Any, Optional[CheckResult]]:
    """Run one blocking google-cloud-storage call off the event loop: (its result, None), or
    (None, the failed result). what names the resource the call needs, e.g. "bucket 'assets'"."""
    import requests
    from google.api_core import exceptions as api
    from google.auth import exceptions as auth

    try:
        return await asyncio.to_thread(call), None
    except auth.DefaultCredentialsError:
        return None, CheckResult.failed(CREDENTIALS_MISSING,
                                        "No credentials_json set, and no Application Default Credentials found")
    except auth.RefreshError:
        # The service account key or the machine's identity could not get a token.
        return None, CheckResult.failed(CREDENTIALS_INVALID, f"{label} rejected the credentials")
    except api.Unauthorized as exc:
        return None, CheckResult.failed(CREDENTIALS_INVALID, f"{label} rejected the credentials ({exc.code})",
                                        provider_code=str(exc.code))
    except api.Forbidden as exc:
        return None, CheckResult.failed(PERMISSION_DENIED, f"{label} refused access to {what} ({exc.code})",
                                        provider_code=str(exc.code))
    except api.NotFound as exc:
        return None, CheckResult.failed(RESOURCE_NOT_FOUND, f"{label}: {what} does not exist ({exc.code})",
                                        provider_code=str(exc.code))
    except (api.DeadlineExceeded, requests.Timeout):
        return None, CheckResult.failed(PROVIDER_TIMEOUT, f"{label} did not answer in time")
    except requests.ConnectionError as exc:
        return None, CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not reach {label}: {exc}")
    except api.GoogleAPICallError as exc:
        return None, CheckResult.unverified(CHECK_INCONCLUSIVE, f"{label} answered {exc.code}",
                                            provider_code=str(exc.code))


async def azure_call(call: Callable[[], Awaitable[Any]], label: str, what: str) -> Tuple[Any, Optional[CheckResult]]:
    """Await one azure-storage-blob (aio) call: (its result, None), or (None, the failed
    result). what names the resource the call needs, e.g. "container 'assets'"."""
    from azure.core import exceptions as az
    from azure.identity import CredentialUnavailableError

    try:
        return await call(), None
    except CredentialUnavailableError:
        return None, CheckResult.failed(CREDENTIALS_MISSING,
                                        "No connection_string or account_key set, and no Azure identity found")
    except az.ClientAuthenticationError as exc:
        # error_code is None when Entra ID, not the storage service, refused the identity.
        suffix = f" ({exc.error_code})" if exc.error_code else ""
        return None, CheckResult.failed(CREDENTIALS_INVALID, f"{label} rejected the credentials{suffix}",
                                        provider_code=exc.error_code)
    except az.ResourceNotFoundError as exc:
        return None, CheckResult.failed(RESOURCE_NOT_FOUND, f"{label}: {what} does not exist ({exc.error_code})",
                                        provider_code=exc.error_code)
    except (az.ServiceRequestTimeoutError, az.ServiceResponseTimeoutError):
        return None, CheckResult.failed(PROVIDER_TIMEOUT, f"{label} did not answer in time")
    except (az.ServiceRequestError, az.ServiceResponseError) as exc:
        return None, CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not reach {label}: {exc}")
    except az.HttpResponseError as exc:
        if exc.status_code == 403:
            return None, CheckResult.failed(PERMISSION_DENIED, f"{label} refused access to {what} ({exc.error_code})",
                                            provider_code=exc.error_code)
        return None, CheckResult.unverified(CHECK_INCONCLUSIVE, f"{label} answered {exc.status_code} ({exc.error_code})",
                                            provider_code=exc.error_code)
