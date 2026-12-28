# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Kirak's AWS client, for the AWS and S3-compatible providers of storage, notifications and vector.
Private to Core: not an app API.

It sends what boto3 / botocore 1.44.18 sent before it, byte for byte where AWS can see it, so every
rule here follows botocore's and names its source (botocore file and line). This part holds:

    signing     SigV4 headers (auth.py:374), S3 presigned GET (auth.py:798), aws-chunked bodies
                with a CRC32 trailer (httpchecksum.py:200)
    hosts       partitions (data/partitions.json), the S3 endpoint rules for buckets and access
                points (data/s3/.../endpoint-rule-set-1.json), SES, SNS and S3 Vectors hosts,
                region-name and host-label checks
    client      AwsClient: the Query (SES, SNS), REST-XML (S3) and REST-JSON (S3 Vectors) calls,
                botocore's error parsing (parsers.py), standard, legacy and adaptive retries
                (retries/standard.py, retryhandler.py, retries/adaptive.py), timeouts, proxies and certificates
                (httpsession.py), the S3 region redirect (utils.py S3RegionRedirectorv2) and the
                parameter checks Kirak's calls can fail (validate.py)

Exception class names equal botocore's: check() reports "The check raised <ClassName>".
"""
from __future__ import annotations

import asyncio
import base64
import email.utils
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import random
import re
import ssl
import time
import types
import urllib.request
import uuid
import weakref
import xml.etree.ElementTree as ET  # noqa: S405 - expat refuses entity expansion
import zlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import certifi
import httpx

from kirak.core import http as kirak_http

ALGORITHM = "AWS4-HMAC-SHA256"
TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
STREAMING_UNSIGNED_PAYLOAD_TRAILER = "STREAMING-UNSIGNED-PAYLOAD-TRAILER"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
# Characters percent_encode leaves as they are (botocore utils.py SAFE_CHARS).
SAFE_CHARS = "-._~"
# Headers never signed (auth.py:65): proxies and HTTP clients may change them.
NOT_SIGNED = frozenset({
    "baggage", "connection", "expect", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "traceparent", "tracestate", "trailer", "transfer-encoding", "upgrade", "user-agent", "x-amzn-trace-id",
})
DEFAULT_PRESIGN_EXPIRES = 3600
CHECKSUM_HEADER = "x-amz-checksum-crc32"
AWS_CHUNK_SIZE = 1024 * 1024  # AwsChunkedWrapper._DEFAULT_CHUNK_SIZE


# --------------------------------------------------------------------------------------------
# Errors (names, texts and hierarchy as botocore's exceptions.py)
# --------------------------------------------------------------------------------------------

class AwsError(Exception):
    """An error raised on this side, before or instead of an AWS answer (botocore's BotoCoreError)."""

    fmt = "An unspecified error occurred"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        super().__init__(self.fmt.format(**kwargs))


class InvalidRegionError(AwsError, ValueError):
    fmt = "Provided region_name '{region_name}' doesn't match a supported format."


class ParamValidationError(AwsError):
    fmt = "Parameter validation failed:\n{report}"


class EndpointResolutionError(AwsError):
    """The settings resolve to no host (an error rule of AWS's endpoint rule set)."""

    fmt = "{msg}"


class UnsupportedS3ConfigurationError(AwsError):
    fmt = "Unsupported configuration when using S3: {msg}"


class UnsupportedS3AccesspointConfigurationError(AwsError):
    fmt = "Unsupported configuration when using S3 access-points: {msg}"


class InvalidHostLabelError(AwsError):
    fmt = 'Invalid host label to be bound to the hostname of the endpoint: "{label}".'


class MissingDependencyException(AwsError):
    fmt = "Missing Dependency: {msg}"


class NoCredentialsError(AwsError):
    fmt = "Unable to locate credentials"


class ConnectionError(AwsError):  # noqa: A001 - botocore's name, which check() reports
    fmt = "An HTTP Client failed to establish a connection: {error}"


class EndpointConnectionError(ConnectionError):
    fmt = 'Could not connect to the endpoint URL: "{endpoint_url}"'


class ConnectTimeoutError(ConnectionError, OSError):  # OSError: botocore's second base is requests'
    fmt = 'Connect timeout on endpoint URL: "{endpoint_url}"'


class ProxyConnectionError(ConnectionError, OSError):
    fmt = 'Failed to connect to proxy URL: "{proxy_url}"'


class SSLError(ConnectionError, OSError):
    fmt = "SSL validation failed for {endpoint_url} {error}"


class HTTPClientError(AwsError):
    fmt = "An HTTP Client raised an unhandled exception: {error}"


class ReadTimeoutError(HTTPClientError, OSError):
    fmt = 'Read timeout on endpoint URL: "{endpoint_url}"'


class ConnectionClosedError(HTTPClientError):
    fmt = 'Connection was closed before we received a valid response from endpoint URL: "{endpoint_url}".'


class ResponseParserError(Exception):
    """An answer that is not the XML it should be (botocore parsers.py: not a BotoCoreError)."""


class ClientError(Exception):
    """AWS answered with an error (botocore exceptions.py:523). response is botocore's dict:
    {"Error": {"Code", "Message", ...}, "ResponseMetadata": {...}}."""

    MSG_TEMPLATE = ("An error occurred ({error_code}) when calling the {operation_name} "
                    "operation{retry_info}: {error_message}")

    def __init__(self, error_response: Dict, operation_name: str):
        metadata = error_response.get("ResponseMetadata", {})
        retry_info = ""
        if metadata.get("MaxAttemptsReached", False) and "RetryAttempts" in metadata:
            retry_info = f" (reached max retries: {metadata['RetryAttempts']})"
        error = error_response.get("Error", {})
        super().__init__(self.MSG_TEMPLATE.format(
            error_code=error.get("Code", "Unknown"), error_message=error.get("Message", "Unknown"),
            operation_name=operation_name, retry_info=retry_info))
        self.response = error_response
        self.operation_name = operation_name


# --------------------------------------------------------------------------------------------
# Signing
# --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    token: Optional[str] = None

    def __repr__(self) -> str:
        return f"Credentials(access_key={self.access_key!r}, secret_key='***', token={'***' if self.token else None})"


def percent_encode(value) -> str:
    """botocore utils.percent_encode: UTF-8, then quote with SAFE_CHARS."""
    return quote(str(value).encode("utf-8"), safe=SAFE_CHARS)


def encode_query(pairs: Iterable[Tuple[str, object]]) -> str:
    """A query string in the order given (utils.percent_encode_sequence)."""
    return "&".join(f"{percent_encode(k)}={percent_encode(v)}" for k, v in pairs)


def encode_key(key: str) -> str:
    """An S3 key in a path ({Key+}: '/' and '~' kept)."""
    return quote(key.encode("utf-8"), safe="/~")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def crc32_base64(data: bytes) -> str:
    return base64.b64encode(zlib.crc32(data).to_bytes(4, "big")).decode("ascii")


def aws_chunked(data: bytes) -> bytes:
    """The body botocore sends with a CRC32 trailer: 1 MiB chunks, then the trailer (an empty
    body is the trailer alone)."""
    out = bytearray()
    for start in range(0, len(data), AWS_CHUNK_SIZE):
        chunk = data[start:start + AWS_CHUNK_SIZE]
        out += b"%x\r\n%s\r\n" % (len(chunk), chunk)
    out += b"0\r\n%s:%s\r\n\r\n" % (CHECKSUM_HEADER.encode("ascii"), crc32_base64(data).encode("ascii"))
    return bytes(out)


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def _signature(secret_key: str, scope: str, stamp: str, canonical_request: str) -> str:
    date, region, service, terminator = scope.split("/")
    key = _hmac(f"AWS4{secret_key}".encode("utf-8"), date)
    for part in (region, service, terminator):
        key = _hmac(key, part)
    to_sign = "\n".join([ALGORITHM, stamp, scope, sha256_hex(canonical_request.encode("utf-8"))])
    return hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def _host_header(url: str) -> str:
    """auth.py _host_from_url: lower case, no default port, IPv6 in brackets."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if _is_ipv6(host):
        host = f"[{host}]"
    default_port = {"http": 80, "https": 443}.get(parts.scheme)
    if parts.port is not None and parts.port != default_port:
        host = f"{host}:{parts.port}"
    return host


def _normalize_path(path: str) -> str:
    """utils.normalize_url_path: dot segments and empty segments removed."""
    if not path:
        return "/"
    out: List[str] = []
    for segment in path.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if out:
                out.pop()
            continue
        out.append(segment)
    first = "/" if path.startswith("/") else ""
    last = "/" if path.endswith("/") and out else ""
    return first + "/".join(out) + last


def _canonical_query(query: str) -> str:
    """From an already encoded query string: pairs sorted, not encoded again (auth.py:289)."""
    if not query:
        return ""
    pairs = []
    for pair in query.split("&"):
        key, _, value = pair.partition("=")
        pairs.append((key, value))
    return "&".join(f"{k}={v}" for k, v in sorted(pairs))


def _headers_to_sign(url: str, headers: Dict[str, str]) -> Dict[str, str]:
    signed: Dict[str, str] = {}
    for name, value in headers.items():
        lower = name.lower()
        if lower not in NOT_SIGNED:
            signed[lower] = value
    signed.setdefault("host", _host_header(url))
    return signed


def _canonical_request(method: str, url: str, signed: Dict[str, str], payload_hash: str, s3: bool) -> str:
    parts = urlsplit(url)
    path = parts.path if s3 else quote(_normalize_path(parts.path), safe="/~")
    names = sorted(signed)
    canonical_headers = "".join(f"{n}:{' '.join(str(signed[n]).split())}\n" for n in names)
    return "\n".join([method.upper(), path or "/", _canonical_query(parts.query), canonical_headers,
                      ";".join(names), payload_hash])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def sign(method: str, url: str, headers: Dict[str, str], body: bytes, *, credentials: Credentials,
         region: str, service: str, s3: bool = False, payload_hash: Optional[str] = None,
         now: Optional[datetime] = None) -> Dict[str, str]:
    """SigV4 in the Authorization header (auth.py:374 SigV4Auth, 493 S3SigV4Auth).

    headers are the request's own (Content-Type, x-amz-* ...); the result adds X-Amz-Date,
    X-Amz-Security-Token, X-Amz-Content-SHA256 (S3 only) and Authorization. Headers botocore adds
    after signing (amz-sdk-*, User-Agent) are added by the caller after this. payload_hash: S3's
    literal values (STREAMING-UNSIGNED-PAYLOAD-TRAILER, UNSIGNED-PAYLOAD); default the body's SHA-256.
    """
    stamp = (now or _now()).strftime(TIMESTAMP_FORMAT)
    out = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "x-amz-date")}
    out["X-Amz-Date"] = stamp
    if credentials.token:
        out["X-Amz-Security-Token"] = credentials.token
    if payload_hash is None:
        payload_hash = sha256_hex(body) if body else EMPTY_SHA256
    if s3:
        out["X-Amz-Content-SHA256"] = payload_hash
    signed = _headers_to_sign(url, out)
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    signature = _signature(credentials.secret_key, scope, stamp,
                           _canonical_request(method, url, signed, payload_hash, s3))
    out["Authorization"] = (f"{ALGORITHM} Credential={credentials.access_key}/{scope}, "
                            f"SignedHeaders={';'.join(sorted(signed))}, Signature={signature}")
    return out


def presign_s3(url: str, *, credentials: Credentials, region: str, expires: int = DEFAULT_PRESIGN_EXPIRES,
               method: str = "GET", service: str = "s3", now: Optional[datetime] = None) -> str:
    """An S3 presigned URL (auth.py:717 SigV4QueryAuth, 798 S3SigV4QueryAuth): only host signed,
    UNSIGNED-PAYLOAD, the auth parameters after the URL's own, the signature last."""
    stamp = (now or _now()).strftime(TIMESTAMP_FORMAT)
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    auth = [("X-Amz-Algorithm", ALGORITHM), ("X-Amz-Credential", f"{credentials.access_key}/{scope}"),
            ("X-Amz-Date", stamp), ("X-Amz-Expires", expires), ("X-Amz-SignedHeaders", "host")]
    if credentials.token is not None:
        auth.append(("X-Amz-Security-Token", credentials.token))
    parts = urlsplit(url)
    query = (parts.query + "&" if parts.query else "") + encode_query(auth)
    signed_url = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    signature = _signature(credentials.secret_key, scope, stamp,
                           _canonical_request(method, signed_url, {"host": _host_header(url)}, UNSIGNED_PAYLOAD, True))
    return f"{signed_url}&X-Amz-Signature={signature}"


# --------------------------------------------------------------------------------------------
# Names: regions, host labels, IP addresses
# --------------------------------------------------------------------------------------------

_REGION_NAME = re.compile(r"^(?![0-9]+$)(?!-)[a-zA-Z0-9-]{,63}(?<!-)$")  # utils.py:1349
_HOST_LABEL = re.compile(r"^(?!-)[a-zA-Z\d-]{1,63}(?<!-)$")           # endpoint_provider.py:46
_IPV4 = re.compile(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}$")                 # compat.py:324


def check_region(region: Optional[str]) -> None:
    """utils.validate_region_name, run when a client is made."""
    if region is not None and not _REGION_NAME.match(region):
        raise InvalidRegionError(region_name=region)


def _valid_host_label(value: Optional[str], allow_subdomains: bool) -> bool:
    if value is None or (not allow_subdomains and "." in value):
        return False
    if allow_subdomains:
        return all(_valid_host_label(label, False) for label in value.split("."))
    return _HOST_LABEL.match(value) is not None


def _virtual_hostable(bucket: str, allow_subdomains: bool) -> bool:
    """aws.isVirtualHostableS3Bucket: 3-63 characters, lower case, not an IPv4 address."""
    if len(bucket) < 3 or bucket.lower() != bucket or _IPV4.match(bucket):
        return False
    return _valid_host_label(bucket, allow_subdomains)


def _is_ipv6(host: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        return False


# --------------------------------------------------------------------------------------------
# Partitions (data/partitions.json)
# --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Partition:
    name: str
    dns_suffix: str
    dual_stack_dns_suffix: str
    region_regex: str
    global_region: Optional[str]  # the partition's "<name>-global" pseudo-region, if it lists one


PARTITIONS = (
    Partition("aws", "amazonaws.com", "api.aws", r"^(us|eu|ap|sa|ca|me|af|il|mx)\-\w+\-\d+$", "aws-global"),
    Partition("aws-cn", "amazonaws.com.cn", "api.amazonwebservices.com.cn", r"^cn\-\w+\-\d+$", "aws-cn-global"),
    Partition("aws-eusc", "amazonaws.eu", "api.amazonwebservices.eu", r"^eusc\-(de)\-\w+\-\d+$", None),
    Partition("aws-iso", "c2s.ic.gov", "api.aws.ic.gov", r"^us\-iso\-\w+\-\d+$", "aws-iso-global"),
    Partition("aws-iso-b", "sc2s.sgov.gov", "api.aws.scloud", r"^us\-isob\-\w+\-\d+$", "aws-iso-b-global"),
    Partition("aws-iso-e", "cloud.adc-e.uk", "api.cloud-aws.adc-e.uk", r"^eu\-isoe\-\w+\-\d+$", "aws-iso-e-global"),
    Partition("aws-iso-f", "csp.hci.ic.gov", "api.aws.hci.ic.gov", r"^us\-isof\-\w+\-\d+$", "aws-iso-f-global"),
    Partition("aws-us-gov", "amazonaws.com", "api.aws", r"^us\-gov\-\w+\-\d+$", "aws-us-gov-global"),
)


def partition(region: Optional[str]) -> Partition:
    """aws.partition: the partition listing the region, else the first whose pattern matches,
    else aws."""
    if region is not None:
        for p in PARTITIONS:
            if region == p.global_region or re.match(p.region_regex, region):
                return p
    return PARTITIONS[0]


# --------------------------------------------------------------------------------------------
# Hosts
# --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class EndpointConfig:
    """What steers the host: the instance's endpoint_url, then AWS_* variables and ~/.aws/config.
    An endpoint URL turns FIPS and dual-stack off (args.py:842-861)."""

    endpoint_url: Optional[str] = None
    use_fips: bool = False
    use_dualstack: bool = False
    # S3 only (the config file's s3 section and AWS_S3_* variables)
    addressing_style: str = "auto"
    use_accelerate: bool = False
    us_east_1_regional: bool = False
    use_arn_region: bool = True
    s3_disable_express_session_auth: bool = False
    s3_disable_multiregion_access_points: bool = False


@dataclass(frozen=True)
class Endpoint:
    """Where a request goes (an S3 bucket's own base URL for S3) and the region and name it is
    signed for."""

    url: str
    signing_region: str
    signing_name: str = "s3"


def join_url(endpoint_url: str, url_path: str) -> str:
    """awsrequest._urljoin: an operation's path after the endpoint's."""
    p = urlsplit(endpoint_url)
    if not url_path or url_path == "/":
        new_path = p.path or "/"
    elif p.path.endswith("/") and url_path.startswith("/"):
        new_path = p.path[:-1] + url_path
    else:
        new_path = p.path + url_path
    return urlunsplit((p.scheme, p.netloc, new_path, p.query, p.fragment))


_SERVICE_PREFIX = {"ses": "email", "sns": "sns", "s3vectors": "s3vectors", "sts": "sts", "sso": "portal.sso",
                   "sso-oidc": "oidc"}
_SNS_GOV_FIPS = {"us-gov-east-1": "https://sns.us-gov-east-1.amazonaws.com",
                 "us-gov-west-1": "https://sns.us-gov-west-1.amazonaws.com"}


def service_endpoint(service: str, region: str, config: EndpointConfig = EndpointConfig()) -> Endpoint:
    """SES (signing name ses, host prefix email), SNS and S3 Vectors from their rule sets; STS, SSO
    and SSO OIDC for the credential sources."""
    if config.endpoint_url:
        return Endpoint(config.endpoint_url, region, service)
    p = partition(region)
    prefix = _SERVICE_PREFIX[service]
    if service == "s3vectors":
        # S3 Vectors has no dual-stack setting: its only hosts are the dual-stack ones.
        name = f"{prefix}-fips" if config.use_fips else prefix
        return Endpoint(f"https://{name}.{region}.{p.dual_stack_dns_suffix}", region, service)
    if service == "sns" and config.use_fips and not config.use_dualstack and region in _SNS_GOV_FIPS:
        return Endpoint(_SNS_GOV_FIPS[region], region, service)
    name = f"{prefix}-fips" if config.use_fips else prefix
    suffix = p.dual_stack_dns_suffix if config.use_dualstack else p.dns_suffix
    return Endpoint(f"https://{name}.{region}.{suffix}", region, service)


@dataclass(frozen=True)
class _Url:
    scheme: str
    authority: str
    path: str
    normalized_path: str
    is_ip: bool


def _parse_url(value: str) -> Optional[_Url]:
    """endpoint_provider parse_url: http(s) only, no query."""
    parts = urlsplit(value)
    try:
        _ = parts.port  # a port that is not a number raises
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.query:
        return None
    normalized = quote(_normalize_path(parts.path))
    if not normalized.endswith("/"):
        normalized += "/"
    host = parts.hostname or ""
    return _Url(parts.scheme, parts.netloc, parts.path, normalized, bool(_IPV4.match(host)) or _is_ipv6(host))


_S3_CONFIGURATION_ERRORS = ("S3 Object Lambda does not support S3 Accelerate", "Accelerate cannot be used with FIPS")
_S3_ACCESS_POINT_ERRORS = ("S3 Outposts does not support", "S3 MRAP does not support", "S3 Object Lambda does not support",
                           "Access Points do not support", "Invalid configuration:", "Client was configured for partition")


def _error(msg: str) -> AwsError:
    """An S3 rule-set error under the name botocore gives it (regions.py:839)."""
    if msg.startswith("Invalid region in ARN: "):
        parts = msg.split("`")
        return InvalidHostLabelError(label=parts[1] if len(parts) > 1 else msg)
    if msg in _S3_CONFIGURATION_ERRORS:
        return UnsupportedS3ConfigurationError(msg=msg)
    if msg.startswith(_S3_ACCESS_POINT_ERRORS):
        return UnsupportedS3AccesspointConfigurationError(msg=msg)
    if msg.lower().startswith("invalid arn:"):
        return ParamValidationError(report=msg)
    return EndpointResolutionError(msg=msg)


_VALID_BUCKET = re.compile(r"^[a-zA-Z0-9.\-_]{1,255}$")  # handlers.py:91
_VALID_S3_ARN = re.compile(
    r"^arn:(aws).*:(s3|s3-object-lambda):[a-z\-0-9]*:[0-9]{12}:accesspoint[/:][a-zA-Z0-9\-.]{1,63}$"
    r"|^arn:(aws).*:s3-outposts:[a-z\-0-9]+:[0-9]{12}:outpost[/:][a-zA-Z0-9\-]{1,63}[/:]accesspoint[/:][a-zA-Z0-9\-]{1,63}$")


def check_bucket(bucket: str) -> None:
    """handlers.validate_bucket_name, run before anything is resolved."""
    if not _VALID_BUCKET.search(bucket) and not _VALID_S3_ARN.search(bucket):
        raise ParamValidationError(report=(
            f'Invalid bucket name "{bucket}": Bucket name must match the regex "{_VALID_BUCKET.pattern}" '
            f'or be an ARN matching the regex "{_VALID_S3_ARN.pattern}"'))


def _presign_uses_global_host(region: str, config: EndpointConfig, dualstack: bool) -> bool:
    """signers._should_use_global_endpoint."""
    if partition(region).name != "aws" or dualstack:
        return False
    if config.us_east_1_regional and region == "us-east-1":
        return False
    return config.addressing_style != "virtual"


def s3_endpoint(bucket: str, region: str, config: EndpointConfig = EndpointConfig(), *,
                presign: bool = False, client_region: Optional[str] = None) -> Endpoint:
    """Where a request for a bucket goes and how it is signed, as botocore resolves it: its S3
    endpoint rule set, in rule order, with the builtins of args.py:820-890 and handlers.py:1180-1220.
    An object's URL is join_url(endpoint.url, "/" + encode_key(key)). client_region: the client's own
    region when region is a redirect's (a presigned URL still signs for the client's)."""
    check_bucket(bucket)
    endpoint = _S3Rules(bucket, region, config, presign).resolve()
    # The host must parse as a URL host (an access point label before an IPv6 address does not).
    _ = urlsplit(endpoint.url).hostname
    if presign and not bucket.startswith("arn:"):
        # Presigned URLs sign for the client's own signing region, not the rule's (signers.py:823):
        # the region given, except aws-global without an endpoint URL (client.py:859).
        signing = client_region or region
        global_scope = signing == "aws-global" and not config.endpoint_url
        return replace(endpoint, signing_region="us-east-1" if global_scope else signing)
    return endpoint


def _tail(value: str, start: int, stop: int) -> Optional[str]:
    """substring(value, start, stop, reverse=true): counted from the end; None when too short."""
    if start >= stop or len(value) < stop or not value.isascii():
        return None
    return value[len(value) - stop:len(value) - start]


# Lengths of an S3 Express availability zone ID before its "--" delimiter, in rule order.
_EXPRESS_ZONE_LENGTHS = (8, 9, 13, 14, 20)


class _S3Rules:
    """The S3 endpoint rule set for one bucket, branch by branch in the rule set's order."""

    def __init__(self, bucket: str, region: str, config: EndpointConfig, presign: bool):
        self.bucket = bucket
        self.region = region
        self.config = config
        endpoint = config.endpoint_url
        self.endpoint = endpoint
        self.accelerate = config.use_accelerate
        self.fips = config.use_fips and not endpoint
        self.dualstack = config.use_dualstack and not endpoint
        self.is_arn = bucket.startswith("arn:")
        if self.accelerate:
            force_path = False
        elif endpoint and ".s3-accelerate." not in f".{urlsplit(endpoint).hostname or ''}.":
            force_path = config.addressing_style != "virtual"
        else:
            force_path = config.addressing_style == "path"
        self.force_path = False if self.is_arn else force_path
        self.use_global = not config.us_east_1_regional and region == "us-east-1"
        self.rule_region = region
        if presign and _presign_uses_global_host(region, config, self.dualstack) and _HOST_LABEL.match(bucket) \
                and not self.force_path and not self.is_arn and not bucket.endswith("--x-s3"):
            # Presigned URLs go to the global host (handlers.py:1211-1218).
            self.rule_region, self.use_global = "aws-global", True
        self.url = _parse_url(endpoint) if endpoint else None

    def resolve(self) -> Endpoint:
        if self.accelerate and self.fips:
            raise _error("Accelerate cannot be used with FIPS")
        if self.endpoint and self.accelerate:
            raise _error("A custom endpoint cannot be combined with S3 Accelerate")
        if self.fips and partition(self.rule_region).name == "aws-cn":
            raise _error("Partition does not support FIPS")
        if self.bucket.endswith("--x-s3"):
            return self._express(6)
        if self.bucket.endswith("--xa-s3"):
            return self._express(7)
        alias = self._outposts_alias()
        if alias:
            return alias
        if self.endpoint and self.url is None:
            raise _error(f"Custom endpoint `{self.endpoint}` was not a valid URI")
        if not self.force_path and _virtual_hostable(self.bucket, False):
            return self._virtual()
        url = self.url
        if url and url.scheme == "http" and _virtual_hostable(self.bucket, True) and not self.force_path \
                and not self.fips and not self.dualstack and not self.accelerate:
            if not _valid_host_label(self.rule_region, False):
                raise _error("Invalid region: region was not a valid DNS name.")
            # This rule signs for {Region} as given, aws-global included.
            return Endpoint(f"{url.scheme}://{self.bucket}.{url.authority}{url.path}", self.rule_region)
        if self.is_arn:
            return self._arn()
        return self._path()

    # ---- buckets ------------------------------------------------------------------------------

    def _client_signing(self, url: str) -> Endpoint:
        """Kirak's S3 client is made with signature_version "s3v4". botocore then takes a rule's
        signing region and name only from a "sigv4" auth scheme (regions.py:690-720); a rule that
        offers only "sigv4-s3express" (S3 Express session auth) or "sigv4a" (multi-region access
        points) is signed as plain S3 for the client's own region (client.py:859), with no
        CreateSession call and no botocore[crt]."""
        global_scope = self.region == "aws-global" and not self.endpoint
        return Endpoint(url, "us-east-1" if global_scope else self.region)

    def _signing_region(self) -> str:
        return "us-east-1" if self.rule_region == "aws-global" else self.rule_region

    def _host(self) -> str:
        """s3[-fips][.dualstack].<region>.<suffix>, or the global s3.<suffix>."""
        region, use_global = self.rule_region, self.use_global
        if region == "aws-global":
            region, use_global = "us-east-1", not (self.fips or self.dualstack)
        suffix = partition(self.rule_region).dns_suffix
        if self.fips or self.dualstack:
            name = ("s3-fips" if self.fips else "s3") + (".dualstack" if self.dualstack else "")
            return f"{name}.{region}.{suffix}"
        if use_global and region == "us-east-1":
            return f"s3.{suffix}"
        return f"s3.{region}.{suffix}"

    def _virtual(self) -> Endpoint:
        p = partition(self.rule_region)
        if not _valid_host_label(self.rule_region, False):
            raise _error("Invalid region: region was not a valid DNS name.")
        if self.accelerate and p.name == "aws-cn":
            raise _error("S3 Accelerate cannot be used in this region")
        signing = self._signing_region()
        if self.accelerate:
            middle = "s3-accelerate.dualstack" if self.dualstack else "s3-accelerate"
            if self.dualstack and self.rule_region == "aws-global":
                middle += ".us-east-1"
            return Endpoint(f"https://{self.bucket}.{middle}.{p.dns_suffix}", signing)
        url = self.url
        if url:
            if url.is_ip:
                return Endpoint(f"{url.scheme}://{url.authority}{url.normalized_path}{self.bucket}", signing)
            return Endpoint(f"{url.scheme}://{self.bucket}.{url.authority}{url.path}", signing)
        return Endpoint(f"https://{self.bucket}.{self._host()}", signing)

    def _path(self) -> Endpoint:
        if self.accelerate:
            raise _error("Path-style addressing cannot be used with S3 Accelerate")
        encoded = percent_encode(self.bucket)
        signing = self._signing_region()
        url = self.url
        if url:
            return Endpoint(f"{url.scheme}://{url.authority}{url.normalized_path}{encoded}", signing)
        return Endpoint(f"https://{self._host()}/{encoded}", signing)

    def _express(self, suffix_length: int) -> Endpoint:
        """Directory buckets (--x-s3) and their access points (--xa-s3): S3 Express One Zone."""
        if self.accelerate:
            raise _error("S3Express does not support S3 Accelerate.")
        bucket, region = self.bucket, self.rule_region
        url = self.url
        if url:
            if url.is_ip:
                return self._express_signing(f"{url.scheme}://{url.authority}/{percent_encode(bucket)}{url.path}")
            if _virtual_hostable(bucket, False):
                return self._express_signing(f"{url.scheme}://{bucket}.{url.authority}{url.path}")
            raise _error("S3Express bucket name is not a valid virtual hostable name.")
        if not _virtual_hostable(bucket, False):
            raise _error("S3Express bucket name is not a valid virtual hostable name.")
        p = partition(region)
        for length in _EXPRESS_ZONE_LENGTHS:
            zone = _tail(bucket, suffix_length, suffix_length + length)
            delimiter = _tail(bucket, suffix_length + length, suffix_length + length + 2)
            if zone is None or delimiter != "--":
                continue
            name = ("s3express-fips-" if self.fips else "s3express-") + zone
            if self.dualstack:
                name += ".dualstack"
            return self._express_signing(f"https://{bucket}.{name}.{region}.{p.dns_suffix}")
        raise _error("Unrecognized S3Express bucket name format.")

    def _express_signing(self, url: str) -> Endpoint:
        """With session auth off the rule's scheme is "sigv4" (signing name s3express); with it on,
        "sigv4-s3express", which an s3v4 client does not take."""
        if self.config.s3_disable_express_session_auth:
            return Endpoint(url, self.rule_region, "s3express")
        return self._client_signing(url)

    def _outposts_alias(self) -> Optional[Endpoint]:
        """An Outposts bucket alias (<name>--op-s3): None when the bucket is not one."""
        bucket, region = self.bucket, self.rule_region
        hardware = _tail(bucket, 49, 50)
        region_prefix = _tail(bucket, 8, 12)
        alias_suffix = _tail(bucket, 0, 7)
        outpost_id = _tail(bucket, 32, 49)
        if None in (hardware, region_prefix, alias_suffix, outpost_id) or alias_suffix != "--op-s3":
            return None
        if not _valid_host_label(outpost_id, False):
            raise _error("Invalid ARN: The outpost Id must only contain a-z, A-Z, 0-9 and `-`.")
        if not _virtual_hostable(bucket, False):
            raise _error("Invalid Outposts Bucket alias - it must be a valid bucket name.")
        if hardware not in ("e", "o"):
            raise _error(f'Unrecognized hardware type: "Expected hardware type o or e but got {hardware}"')
        label = "ec2" if hardware == "e" else f"op-{outpost_id}"
        if region_prefix == "beta":
            if not self.endpoint:
                raise _error("Expected a endpoint to be specified but no endpoint was found")
            if self.url:
                return Endpoint(f"https://{bucket}.{label}.{self.url.authority}", region, "s3-outposts")
        return Endpoint(f"https://{bucket}.{label}.s3-outposts.{region}.{partition(region).dns_suffix}", region,
                        "s3-outposts")

    # ---- ARNs ---------------------------------------------------------------------------------

    def _arn(self) -> Endpoint:
        arn = _parse_arn(self.bucket)
        if arn is None:
            raise _error(f"Invalid ARN: `{self.bucket}` was not a valid ARN")
        if not arn.resource[0]:
            raise _error("Invalid ARN: No ARN type specified")
        if arn.service == "s3-object-lambda":
            return self._object_lambda(arn)
        if arn.resource[0] == "accesspoint":
            return self._access_point(arn)
        if arn.service == "s3-outposts":
            return self._outposts_arn(arn)
        raise _error(f"Invalid ARN: Unrecognized format: {self.bucket} (type: {arn.resource[0]})")

    def _check_arn_location(self, arn: "_Arn") -> Partition:
        """The checks every regional ARN gets: region match, partition match, region label."""
        if not self.config.use_arn_region and arn.region != self.rule_region:
            raise _error(f"Invalid configuration: region from ARN `{arn.region}` does not match client region "
                         f"`{self.rule_region}` and UseArnRegion is `false`")
        bucket_partition, client_partition = partition(arn.region), partition(self.rule_region)
        if bucket_partition.name != client_partition.name:
            raise _error(f"Client was configured for partition `{client_partition.name}` but ARN "
                         f"(`{self.bucket}`) has `{bucket_partition.name}`")
        if not _valid_host_label(arn.region, True):
            raise _error(f"Invalid region in ARN: `{arn.region}` (invalid DNS name)")
        return bucket_partition

    def _access_point(self, arn: "_Arn") -> Endpoint:
        name = arn.part(1)
        if not name:
            raise _error("Invalid ARN: Expected a resource of the format `accesspoint:<accesspoint name>` but no "
                         "name was provided")
        if not arn.region:
            return self._multi_region_access_point(arn, name)
        if arn.part(2) is not None:
            raise _error("Invalid ARN: The ARN may only contain a single resource component after `accesspoint`.")
        p = self._check_arn_location(arn)
        if arn.service != "s3":
            raise _error(f"Invalid ARN: The ARN was not for the S3 service, found: {arn.service}")
        if not _valid_host_label(arn.account, False):
            raise _error(f"Invalid ARN: The account id may only contain a-z, A-Z, 0-9 and `-`. Found: `{arn.account}`")
        if not _valid_host_label(name, False):
            raise _error(f"Invalid ARN: The access point name may only contain a-z, A-Z, 0-9 and `-`. Found: `{name}`")
        if self.accelerate:
            raise _error("Access Points do not support S3 Accelerate")
        label = f"{name}-{arn.account}"
        if self.url:
            return Endpoint(f"{self.url.scheme}://{label}.{self.url.authority}{self.url.path}", arn.region)
        host = ("s3-accesspoint-fips" if self.fips else "s3-accesspoint") + (".dualstack" if self.dualstack else "")
        return Endpoint(f"https://{label}.{host}.{arn.region}.{p.dns_suffix}", arn.region)

    def _multi_region_access_point(self, arn: "_Arn", name: str) -> Endpoint:
        if not _valid_host_label(name, True):
            raise _error("Invalid Access Point Name")
        if self.dualstack:
            raise _error("S3 MRAP does not support dual-stack")
        if self.fips:
            raise _error("S3 MRAP does not support FIPS")
        if self.accelerate:
            raise _error("S3 MRAP does not support S3 Accelerate")
        if self.config.s3_disable_multiregion_access_points:
            raise _error("Invalid configuration: Multi-Region Access Point ARNs are disabled.")
        p = partition(self.rule_region)
        if p.name != arn.partition:
            raise _error(f"Client was configured for partition `{p.name}` but bucket referred to partition "
                         f"`{arn.partition}`")
        return self._client_signing(f"https://{name}.accesspoint.s3-global.{p.dns_suffix}")

    def _object_lambda(self, arn: "_Arn") -> Endpoint:
        if arn.resource[0] != "accesspoint":
            raise _error(f"Invalid ARN: Object Lambda ARNs only support `accesspoint` arn types, but found: "
                         f"`{arn.resource[0]}`")
        name = arn.part(1)
        if not name:
            raise _error("Invalid ARN: Expected a resource of the format `accesspoint:<accesspoint name>` but no "
                         "name was provided")
        if self.dualstack:
            raise _error("S3 Object Lambda does not support Dual-stack")
        if self.accelerate:
            raise _error("S3 Object Lambda does not support S3 Accelerate")
        if not arn.region:
            raise _error("Invalid ARN: bucket ARN is missing a region")
        if arn.part(2) is not None:
            raise _error("Invalid ARN: The ARN may only contain a single resource component after `accesspoint`.")
        p = self._check_arn_location(arn)
        if arn.account == "":
            raise _error("Invalid ARN: Missing account id")
        if not _valid_host_label(arn.account, False):
            raise _error(f"Invalid ARN: The account id may only contain a-z, A-Z, 0-9 and `-`. Found: `{arn.account}`")
        if not _valid_host_label(name, False):
            raise _error(f"Invalid ARN: The access point name may only contain a-z, A-Z, 0-9 and `-`. Found: `{name}`")
        label = f"{name}-{arn.account}"
        if self.url:
            return Endpoint(f"{self.url.scheme}://{label}.{self.url.authority}{self.url.path}", arn.region,
                            "s3-object-lambda")
        host = "s3-object-lambda-fips" if self.fips else "s3-object-lambda"
        return Endpoint(f"https://{label}.{host}.{arn.region}.{p.dns_suffix}", arn.region, "s3-object-lambda")

    def _outposts_arn(self, arn: "_Arn") -> Endpoint:
        if self.dualstack:
            raise _error("S3 Outposts does not support Dual-stack")
        if self.fips:
            raise _error("S3 Outposts does not support FIPS")
        if self.accelerate:
            raise _error("S3 Outposts does not support S3 Accelerate")
        if arn.part(4) is not None:
            raise _error("Invalid Arn: Outpost Access Point ARN contains sub resources")
        outpost_id = arn.part(1)
        if outpost_id is None:
            raise _error("Invalid ARN: The Outpost Id was not set")
        if not _valid_host_label(outpost_id, False):
            raise _error(f"Invalid ARN: The outpost Id may only contain a-z, A-Z, 0-9 and `-`. Found: `{outpost_id}`")
        p = self._check_arn_location(arn)
        if not _valid_host_label(arn.account, False):
            raise _error(f"Invalid ARN: The account id may only contain a-z, A-Z, 0-9 and `-`. Found: `{arn.account}`")
        kind = arn.part(2)
        if kind is None:
            raise _error("Invalid ARN: Expected a 4-component resource")
        name = arn.part(3)
        if name is None:
            raise _error("Invalid ARN: expected an access point name")
        if kind != "accesspoint":
            raise _error(f"Expected an outpost type `accesspoint`, found {kind}")
        if not _valid_host_label(name, False):
            raise _error(f"Invalid ARN: The access point name may only contain a-z, A-Z, 0-9 and `-`. Found: `{name}`")
        label = f"{name}-{arn.account}.{outpost_id}"
        if self.url:
            return Endpoint(f"https://{label}.{self.url.authority}", arn.region, "s3-outposts")
        return Endpoint(f"https://{label}.s3-outposts.{arn.region}.{p.dns_suffix}", arn.region, "s3-outposts")


@dataclass(frozen=True)
class _Arn:
    partition: str
    service: str
    region: str
    account: str
    resource: List[str]

    def part(self, index: int) -> Optional[str]:
        return self.resource[index] if index < len(self.resource) else None


def _parse_arn(value: str) -> Optional[_Arn]:
    """aws.parseArn: arn:<partition>:<service>:<region>:<account>:<resource>, the resource split on
    ':' and '/'."""
    parts = value.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or not (parts[1] and parts[2] and parts[5]):
        return None
    return _Arn(parts[1], parts[2], parts[3], parts[4], parts[5].replace(":", "/").split("/"))


# --------------------------------------------------------------------------------------------
# Parameter validation (botocore validate.py: the checks Kirak's calls can fail)
# --------------------------------------------------------------------------------------------

def missing(where: str, name: str, value) -> Optional[str]:
    return f'Missing required parameter in {where}: "{name}"' if value is None else None


def not_a_string(name: str, value) -> Optional[str]:
    if isinstance(value, str):
        return None
    return (f"Invalid type for parameter {name}, value: {value}, type: {type(value)}, "
            f"valid types: {str!r}")


def not_an_int(name: str, value) -> Optional[str]:
    if isinstance(value, int):
        return None
    return (f"Invalid type for parameter {name}, value: {value}, type: {type(value)}, "
            f"valid types: {int!r}")


def too_short(name: str, value, minimum: int) -> Optional[str]:
    """Strings, bytes and lists: their length."""
    if value is None or len(value) >= minimum:
        return None
    return f"Invalid length for parameter {name}, value: {len(value)}, valid min length: {minimum}"


def too_small(name: str, value, minimum: int) -> Optional[str]:
    if value is None or value >= minimum:
        return None
    return f"Invalid value for parameter {name}, value: {value}, valid min value: {minimum}"


def validate(*problems: Optional[str]) -> None:
    """Raise ParamValidationError with every problem found, before anything is sent."""
    found = [p for p in problems if p]
    if found:
        raise ParamValidationError(report="\n".join(found))


# --------------------------------------------------------------------------------------------
# Client: sending, error parsing, retries, S3 region redirect
# --------------------------------------------------------------------------------------------

DEFAULT_TIMEOUT_SECONDS = 60.0
STANDARD, LEGACY, ADAPTIVE = "standard", "legacy", "adaptive"
QUERY_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=utf-8"
JSON_CONTENT_TYPE = "application/json"
# retries/standard.py
_STANDARD_ATTEMPTS = 3
_MAX_BACKOFF = 20
_THROTTLING_SCALE = 1
_NON_THROTTLING_SCALE = 0.05
_RETRY_AFTER_HEADER = "x-amz-retry-after"
_RETRY_AFTER_MAX_ADDITIONAL = 5
_QUOTA_CAPACITY = 500
_RETRY_COST = 14
_THROTTLING_RETRY_COST = 5
_NO_RETRY_INCREMENT = 1
_TRANSIENT_STATUSES = (500, 502, 503, 504)
_TRANSIENT_CODES = ("RequestTimeout", "RequestTimeoutException", "PriorRequestNotComplete")
_THROTTLING_CODES = (
    "Throttling", "ThrottlingException", "ThrottledException", "RequestThrottledException",
    "TooManyRequestsException", "ProvisionedThroughputExceededException", "TransactionInProgressException",
    "RequestLimitExceeded", "BandwidthLimitExceeded", "LimitExceededException", "RequestThrottled",
    "SlowDown", "PriorRequestNotComplete", "EC2ThrottledException")
# retryhandler.py and data/_retry.json
_LEGACY_ATTEMPTS = 5
_LEGACY_STATUSES = (429, 500, 502, 503, 504, 509)
_LEGACY_THROTTLING_CODES = ("Throttling", "ThrottlingException", "ThrottledException", "RequestThrottledException",
                            "ProvisionedThroughputExceededException")
_LEGACY_S3_CODES = ("RequestTimeout", "BadDigest")
# utils.py S3RegionRedirectorv2
_REDIRECT_STATUSES = (301, 302, 307)

# A modeled error code of an operation -> None (not retryable), False (retryable), True (retryable
# throttling): the "retryable" traits of botocore's service model, which steer standard retries.
ModeledErrors = Mapping[str, Optional[bool]]
CredentialSource = Callable[[], Awaitable[Optional[Credentials]]]
_NO_ERRORS: ModeledErrors = types.MappingProxyType({})

# Indirections so tests can skip real waiting and fix the jitter.
_sleep = asyncio.sleep
_random = random.random
_clock = time.time
_TOKEN_TOLERANCE = 1e-9


@dataclass(frozen=True)
class RetryPolicy:
    """retry_mode and total_max_attempts (AWS_RETRY_MODE / AWS_MAX_ATTEMPTS, or a module's own)."""

    mode: str = STANDARD
    total_attempts: Optional[int] = None

    def attempts(self) -> int:
        if self.total_attempts:
            return self.total_attempts
        return _LEGACY_ATTEMPTS if self.mode == LEGACY else _STANDARD_ATTEMPTS


@dataclass(frozen=True)
class Response:
    status: int
    headers: httpx.Headers
    body: bytes

    def xml(self) -> ET.Element:
        return parse_xml(self.body)

    def json(self) -> Dict[str, Any]:
        return json.loads(self.body) if self.body else {}


def _form_value(value: object) -> str:
    """serialize.py QuerySerializer: booleans as true/false, numbers as their text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def parse_xml(body: bytes) -> ET.Element:
    """An AWS XML answer with its namespaces dropped from the tags (parsers.py _node_tag)."""
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(), encoding="utf-8")
        parser.feed(body)
        root = parser.close()
    except ET.ParseError as e:
        raise ResponseParserError(f"Unable to parse response ({e}), invalid XML received. "
                                  f"Further retries may succeed:\n{body!r}") from None
    for node in root.iter():
        node.tag = _NAMESPACE.sub("", node.tag)
    return root


_NAMESPACE = re.compile(r"^\{.*?\}")


def _xml_to_dict(node: ET.Element) -> Dict[str, Any]:
    """parsers.py _build_name_to_xml_node + _replace_nodes: repeated tags become lists of nodes,
    and only the first of a list is expanded."""
    if isinstance(node, list):
        node = node[0]
    out: Dict[str, Any] = {}
    for child in node:
        if child.tag in out:
            prior = out[child.tag]
            out[child.tag] = (prior if isinstance(prior, list) else [prior]) + [child]
        else:
            out[child.tag] = child
    for key, value in out.items():
        out[key] = _xml_to_dict(value) if len(value) else value.text
    return out


def _http_status_error(response: Response, metadata: Dict[str, Any]) -> Dict[str, Any]:
    return {"Error": {"Code": str(response.status), "Message": http.client.responses.get(response.status, "")},
            "ResponseMetadata": metadata}


def _is_generic_error(response: Response) -> bool:
    if response.status < 500:
        return False
    body = response.body.strip()
    return body.startswith(b"<html>") or not body


def _query_error(response: Response) -> Dict[str, Any]:
    parsed = _xml_to_dict(parse_xml(response.body))
    if "Errors" in parsed:
        parsed.update(parsed.pop("Errors"))
    if "RequestId" in parsed:
        parsed["ResponseMetadata"] = {"RequestId": parsed.pop("RequestId")}
    return parsed


def _rest_xml_error(response: Response) -> Dict[str, Any]:
    headers = response.headers
    metadata = {"RequestId": headers.get("x-amz-request-id", ""), "HostId": headers.get("x-amz-id-2", "")}
    if not response.body:
        return _http_status_error(response, metadata)
    try:
        root = parse_xml(response.body)
    except ResponseParserError:
        return _http_status_error(response, metadata)
    parsed = _xml_to_dict(root)
    if root.tag == "Error":
        parsed.pop("RequestId", "")
        parsed.pop("HostId", "")
        if "x-amz-request-id" in headers:
            return {"Error": parsed, "ResponseMetadata": metadata}
        return {"Error": parsed, "ResponseMetadata": {}}
    if "RequestId" in parsed:
        parsed["ResponseMetadata"] = {"RequestId": parsed.pop("RequestId")}
    return {"Error": {"Message": "", "Code": "", **parsed.pop("Error", {})}, **parsed}


def _json_body(body: bytes) -> Dict[str, Any]:
    if not body:
        return {}
    text = body.decode("utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return {"message": text}


def _rest_json_error(response: Response) -> Dict[str, Any]:
    body = _json_body(response.body)
    code = body.get("__type", str(response.status))
    if ":" in code:
        code = code.split(":", 1)[0]
    if "#" in code:
        code = code.rsplit("#", 1)[1]
    error = {"Error": {"Message": body.get("message", body.get("Message", "")), "Code": code},
             "ResponseMetadata": {}}
    if "x-amzn-requestid" in response.headers:
        error["ResponseMetadata"]["RequestId"] = response.headers["x-amzn-requestid"]
    header_code = response.headers.get("x-amzn-errortype")
    if header_code is None and ("code" in body or "Code" in body):
        header_code = body.get("code", body.get("Code", ""))
    if isinstance(header_code, str):
        error["Error"]["Code"] = header_code.split(":", 1)[0].rsplit("#", 1)[-1]
    return error


_ERROR_PARSERS = {"query": _query_error, "rest-xml": _rest_xml_error, "rest-json": _rest_json_error}


def parse_error(protocol: str, response: Response) -> Dict[str, Any]:
    """botocore's parsed error response for a status of 301 and above (parsers.py:598, 727, 1412)."""
    parsed = (_http_status_error(response, {}) if _is_generic_error(response)
              else _ERROR_PARSERS[protocol](response))
    metadata = parsed.setdefault("ResponseMetadata", {})
    metadata["HTTPStatusCode"] = response.status
    metadata["HTTPHeaders"] = {k.lower(): v for k, v in response.headers.items()}
    return parsed


def _mask_proxy_url(proxy_url: str) -> str:
    """utils.py mask_proxy_url: the proxy's user name and password become ***."""
    parts = urlsplit(proxy_url)
    if not parts.username and not parts.password:
        return proxy_url
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, f"***:***@{host}", parts.path, parts.query, parts.fragment))


class _HostnameCheckedSSLObject(ssl.SSLObject):
    """urllib3's own hostname check after the handshake, as under botocore's context, so a
    mismatch reads as it did: "hostname 'x' doesn't match either of 'a', 'b'"."""

    def do_handshake(self) -> None:
        super().do_handshake()
        _match_hostname(self.getpeercert(), self.server_hostname)


def _match_hostname(cert: Dict[str, Any], hostname: str) -> None:
    """urllib3 util/ssl_match_hostname.py match_hostname; commonName is checked, as botocore's
    context leaves hostname_checks_common_name on."""
    try:
        host_ip = ipaddress.ip_address(hostname)
    except ValueError:
        host_ip = None
    names = []
    for key, value in cert.get("subjectAltName", ()):
        if key == "DNS":
            if host_ip is None and _dns_name_match(value, hostname):
                return
            names.append(value)
        elif key == "IP Address":
            if host_ip is not None and ipaddress.ip_address(value.rstrip()).packed == host_ip.packed:
                return
            names.append(value)
    if host_ip is None and not names:
        for part in cert.get("subject", ()):
            for key, value in part:
                if key != "commonName":
                    continue
                if _dns_name_match(value, hostname):
                    return
                names.append(value)
    if len(names) > 1:
        raise _certificate_error(f"hostname {hostname!r} doesn't match either of {', '.join(map(repr, names))}")
    if names:
        raise _certificate_error(f"hostname {hostname!r} doesn't match {names[0]!r}")
    raise _certificate_error("no appropriate subjectAltName fields were found")


def _certificate_error(text: str) -> ssl.CertificateError:
    """An ssl error, so the TLS layer and httpx pass it on as a connect error; with an error
    number, str() is the text alone."""
    return ssl.CertificateError(ssl.SSL_ERROR_SSL, text)


def _dns_name_match(name: str, hostname: str) -> bool:
    """urllib3 _dnsname_match: RFC 6125 section 6.4.3, one wildcard in the leftmost label."""
    if not name:
        return False
    leftmost, *rest = name.split(".")
    wildcards = leftmost.count("*")
    if wildcards > 1:
        raise _certificate_error("too many wildcards in certificate DNS name: " + repr(name))
    if not wildcards:
        return name.lower() == hostname.lower()
    if leftmost == "*":
        first = "[^.]+"
    elif leftmost.startswith("xn--") or hostname.startswith("xn--"):
        first = re.escape(leftmost)
    else:
        first = re.escape(leftmost).replace(r"\*", "[^.]*")
    pattern = r"\A" + r"\.".join([first, *map(re.escape, rest)]) + r"\Z"
    return re.match(pattern, hostname, re.IGNORECASE) is not None


def _caused_by_ssl(error: Optional[BaseException]) -> bool:
    """Whether an ssl error is behind error: httpx wraps httpcore's error, which wraps ssl's."""
    for _ in range(5):
        if error is None:
            return False
        if isinstance(error, ssl.SSLError):
            return True
        error = error.__cause__ or error.__context__
    return False


def _transport_error(error: httpx.TransportError, url: str, proxy: Optional[str]) -> AwsError:
    """An httpx failure as the botocore error urllib3's would have become (httpsession.py:465)."""
    tls_failure = _caused_by_ssl(error)
    if proxy and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)) and not tls_failure:
        # urllib3 wraps a failure before the proxy answered as ProxyError (_wrap_proxy_error).
        return ProxyConnectionError(proxy_url=_mask_proxy_url(proxy), error=error)
    if isinstance(error, httpx.ConnectTimeout):
        return ConnectTimeoutError(endpoint_url=url, error=error)
    if isinstance(error, httpx.TimeoutException):
        return ReadTimeoutError(endpoint_url=url, error=error)
    if isinstance(error, httpx.ProxyError):
        return ProxyConnectionError(proxy_url=_mask_proxy_url(proxy or ""), error=error)
    if isinstance(error, httpx.ConnectError):
        if tls_failure:
            return SSLError(endpoint_url=url, error=error)
        return EndpointConnectionError(endpoint_url=url, error=error)
    if isinstance(error, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)):
        return ConnectionClosedError(endpoint_url=url, error=error)
    return HTTPClientError(error=error)


def _proxy_for(url: str, proxies: Optional[Mapping[str, str]]) -> Optional[str]:
    """httpsession.py ProxyConfiguration: the config's proxies, else urllib's (environment, then the
    Windows registry or macOS settings), skipping hosts NO_PROXY bypasses."""
    parts = urlsplit(url)
    if proxies is None:
        try:
            if urllib.request.proxy_bypass(parts.netloc):
                return None
        except (OSError, TypeError, ValueError):
            pass
        proxies = urllib.request.getproxies()
    return proxies.get(parts.scheme)


class _CallClient(httpx.AsyncClient):
    """Closing ends one call; the AwsClient's transport stays open for the next and for the calls
    still in flight (httpx closes the transport in __aexit__ itself, not through aclose())."""

    async def aclose(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> None:
        return None


class _RateLimiter:
    """Adaptive mode's client-side rate limit (retries/adaptive.py ClientRateLimiter): off until
    the first throttling answer, then a token bucket whose rate follows a CUBIC curve
    (throttling.py CubicCalculator) bounded by twice the measured send rate (RateClocker)."""

    _MAX_RATE_ADJUST_SCALE = 2.0
    _SMOOTHING = 0.8
    _TIME_BUCKET_SCALE = 2  # 1 / 0.5 s buckets
    _SCALE_CONSTANT = 0.4
    _BETA = 0.7
    _MIN_RATE = 0.5

    def __init__(self) -> None:
        now = _clock()
        self.enabled = False
        self._lock = asyncio.Lock()
        # RateClocker
        self.measured_rate = 0.0
        self._last_bucket = float(math.floor(now))
        self._count = 0
        # CubicCalculator
        self._w_max = 0.0
        self._k = self._zero_point()
        self._last_fail = now
        # TokenBucket
        self._capacity = 0.0
        self._max_capacity = 1.0
        self._last_refill: Optional[float] = None
        self.fill_rate = 1.0
        self._set_max_rate(1.0)

    async def acquire(self) -> None:
        """Before each attempt, once enabled: one token, waiting for it if need be."""
        if not self.enabled:
            return
        async with self._lock:
            self._refill()
            # The tolerance stops a float remainder from asking for waits too short to move the clock.
            while 1 - self._capacity > _TOKEN_TOLERANCE:
                await _sleep((1 - self._capacity) / self.fill_rate)
                self._refill()
            self._capacity = max(self._capacity - 1, 0.0)

    def on_response(self, throttling: bool) -> None:
        """After each attempt, an answer or not (adaptive.py on_receiving_response)."""
        measured = self._record()
        now = _clock()
        if not throttling:
            new_rate = self._SCALE_CONSTANT * (now - self._last_fail - self._k) ** 3 + self._w_max
        else:
            rate = measured if not self.enabled else min(measured, self.fill_rate)
            self._w_max = rate
            self._k = self._zero_point()
            self._last_fail = now
            new_rate = rate * self._BETA
            self.enabled = True
        self._set_max_rate(min(new_rate, self._MAX_RATE_ADJUST_SCALE * measured))

    def _zero_point(self) -> float:
        return ((self._w_max * (1 - self._BETA)) / self._SCALE_CONSTANT) ** (1 / 3.0)

    def _record(self) -> float:
        now = _clock()
        bucket = math.floor(now * self._TIME_BUCKET_SCALE) / self._TIME_BUCKET_SCALE
        self._count += 1
        if bucket > self._last_bucket:
            current = self._count / float(bucket - self._last_bucket)
            self.measured_rate = current * self._SMOOTHING + self.measured_rate * (1 - self._SMOOTHING)
            self._count = 0
            self._last_bucket = bucket
        return self.measured_rate

    def _set_max_rate(self, value: float) -> None:
        self._refill()
        self.fill_rate = max(value, self._MIN_RATE)
        self._max_capacity = value if value >= 1 else 1
        self._capacity = min(self._capacity, self._max_capacity)

    def _refill(self) -> None:
        now = _clock()
        if self._last_refill is None:
            self._last_refill = now
            return
        self._capacity = min(self._max_capacity, self._capacity + (now - self._last_refill) * self.fill_rate)
        self._last_refill = now


class _RetryQuota:
    """retries/quota.py RetryQuota: shared by every call of one client."""

    def __init__(self) -> None:
        self.available = _QUOTA_CAPACITY

    def acquire(self, amount: int) -> bool:
        if amount > self.available:
            return False
        self.available -= amount
        return True

    def release(self, amount: int) -> None:
        self.available = min(_QUOTA_CAPACITY, self.available + amount)


@dataclass
class _Request:
    method: str
    url: str
    headers: Dict[str, str]
    body: bytes
    endpoint: Endpoint
    s3: bool = False
    payload_hash: Optional[str] = None


@dataclass
class _Outcome:
    """One attempt: an answer, or the error raised instead."""

    response: Optional[Response] = None
    error: Optional[Exception] = None
    parsed: Optional[Dict[str, Any]] = None

    def code(self) -> Optional[str]:
        return self.parsed.get("Error", {}).get("Code") if self.parsed else None


class AwsClient:
    """One service in one region, as a boto3 client was: it signs, sends, parses errors, retries
    and (S3) follows a bucket to its region. Calls return the raw answer of a success and raise
    ClientError or a botocore-named error otherwise."""

    def __init__(self, service: str, region: str, credentials: Optional[CredentialSource], *,
                 config: EndpointConfig = EndpointConfig(), retry: RetryPolicy = RetryPolicy(),
                 connect_timeout: float = DEFAULT_TIMEOUT_SECONDS, read_timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 proxies: Optional[Mapping[str, str]] = None, ca_bundle: Optional[str] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.service = service
        self.region = region
        self.config = config
        self.retry = retry
        self._credentials = credentials
        self._timeout = httpx.Timeout(read_timeout, connect=connect_timeout)
        self._read_timeout = read_timeout
        self._proxies = proxies
        self._ca_bundle = ca_bundle
        self._transport = transport  # tests; otherwise one per proxy, made on first use
        self._transports: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[Optional[str], httpx.AsyncBaseTransport]]" = \
            weakref.WeakKeyDictionary()
        self._quota = _RetryQuota()
        self._limiter = _RateLimiter() if retry.mode == ADAPTIVE else None
        self._bucket_regions: Dict[str, str] = {}

    # ---- protocols ----------------------------------------------------------------------------

    async def query(self, action: str, version: str, params: Iterable[Tuple[str, object]], *,
                    errors: ModeledErrors = _NO_ERRORS) -> ET.Element:
        """SES and SNS (Query protocol): a form POST; returns the <{action}Result> element."""
        endpoint = service_endpoint(self.service, self.region, self.config)
        # awsrequest.py prepare_body: the form is urlencode()d (spaces as "+"), not SigV4-encoded.
        pairs = [("Action", action), ("Version", version), *params]
        body = urlencode([(k, _form_value(v)) for k, v in pairs]).encode()
        request = _Request("POST", join_url(endpoint.url, "/"), {"Content-Type": QUERY_CONTENT_TYPE}, body,
                           endpoint)
        response = await self._call(action, "query", request, errors)
        result = parse_xml(response.body).find(f"{action}Result")
        return result if result is not None else ET.Element(f"{action}Result")

    async def rest_json(self, operation: str, path: str, payload: Optional[Mapping[str, Any]], *,
                        method: str = "POST", query: Iterable[Tuple[str, object]] = (),
                        headers: Optional[Mapping[str, str]] = None,
                        errors: ModeledErrors = _NO_ERRORS) -> Dict[str, Any]:
        """S3 Vectors, SSO and SSO OIDC (REST-JSON): returns the decoded answer. payload None sends
        no body (a GET)."""
        endpoint = service_endpoint(self.service, self.region, self.config)
        url = join_url(endpoint.url, path)
        pairs = list(query)
        if pairs:
            url += "?" + encode_query(pairs)
        own = dict(headers or {})
        body = b""
        if payload is not None:
            body = json.dumps(payload).encode()
            own["Content-Type"] = JSON_CONTENT_TYPE
        request = _Request(method, url, own, body, endpoint)
        response = await self._call(operation, "rest-json", request, errors)
        return response.json()

    async def s3(self, operation: str, method: str, bucket: str, key: Optional[str] = None, *,
                 query: Iterable[Tuple[str, object]] = (), headers: Optional[Mapping[str, str]] = None,
                 body: bytes = b"", checksum: bool = False, payload_signing: Optional[bool] = None,
                 errors: ModeledErrors = _NO_ERRORS) -> Response:
        """S3 (REST-XML). checksum: a CRC32 of the body as botocore's when_supported default adds
        to PutObject: an aws-chunked body with a trailer over https, a header over http.
        payload_signing: the s3 section's payload_signing_enabled; False sends UNSIGNED-PAYLOAD
        (auth.py:520 _should_sha256_sign_payload)."""
        endpoint = self.s3_endpoint(bucket)
        url = join_url(endpoint.url, "/" + encode_key(key) if key else "/")
        pairs = list(query)
        if pairs:
            url += "?" + encode_query(pairs)
        own = dict(headers or {})
        payload_hash = None
        if checksum:
            own["x-amz-sdk-checksum-algorithm"] = "CRC32"
        if checksum and url.startswith("https:"):
            own.update({"Content-Encoding": "aws-chunked", "X-Amz-Trailer": CHECKSUM_HEADER,
                        "X-Amz-Decoded-Content-Length": str(len(body))})
            body, payload_hash = aws_chunked(body), STREAMING_UNSIGNED_PAYLOAD_TRAILER
        elif checksum:
            own[CHECKSUM_HEADER] = crc32_base64(body)
        if payload_hash is None and payload_signing is False:
            payload_hash = UNSIGNED_PAYLOAD
        request = _Request(method, url, own, body, endpoint, s3=True, payload_hash=payload_hash)
        return await self._call(operation, "rest-xml", request, errors, bucket=bucket)

    def s3_endpoint(self, bucket: str, *, presign: bool = False) -> Endpoint:
        """The bucket's endpoint for the region a redirect found, once one has (utils.py
        redirect_from_cache: presigned URLs included, though they sign for the client's region)."""
        return s3_endpoint(bucket, self._bucket_regions.get(bucket, self.region), self.config, presign=presign,
                           client_region=self.region)

    # ---- the call loop ------------------------------------------------------------------------

    async def _call(self, operation: str, protocol: str, request: _Request, errors: ModeledErrors, *,
                    bucket: Optional[str] = None) -> Response:
        """endpoint.py _send_request with the standard (or legacy) retry handler and, for S3, the
        region redirector."""
        attempt = 1
        acquired: Optional[int] = None
        redirected = bucket is None or bucket.startswith("arn:")
        context = {"invocation_id": str(uuid.uuid4()), "ttl": None}
        while True:
            if self._limiter is not None:
                await self._limiter.acquire()
            outcome = await self._attempt(request, attempt, context, protocol)
            if self._limiter is not None:
                self._limiter.on_response(self._throttling(outcome, errors))
            if outcome.response is not None and outcome.parsed is None:
                if self.retry.mode != LEGACY:
                    self._quota.release(acquired or _NO_RETRY_INCREMENT)
                return outcome.response
            if not redirected and outcome.response is not None and outcome.parsed is not None:
                region = await self._redirect_region(operation, bucket, outcome)
                if region:
                    request = self._redirect(request, bucket, region)
                    redirected = True
                    await _sleep(0)  # the redirector's "retry after 0 seconds"
                    attempt += 1
                    continue
            delay = self._retry_delay(attempt, outcome, errors)
            if delay is not None and self.retry.mode != LEGACY:
                cost = _THROTTLING_RETRY_COST if self._throttling(outcome, errors) else _RETRY_COST
                if self._quota.acquire(cost):
                    acquired = cost
                else:
                    delay = None
            if delay is not None:
                await _sleep(delay)
                attempt += 1
                continue
            if outcome.error is not None:
                raise outcome.error
            assert outcome.parsed is not None
            outcome.parsed["ResponseMetadata"]["RetryAttempts"] = attempt - 1
            raise ClientError(outcome.parsed, operation)

    async def _attempt(self, request: _Request, attempt: int, context: Dict[str, Any], protocol: str) -> _Outcome:
        if self._credentials is None:  # an unsigned call (STS web identity, SSO)
            headers = dict(request.headers)
        else:
            credentials = await self._credentials()
            if credentials is None:
                raise NoCredentialsError()
            headers = sign(request.method, request.url, request.headers, request.body, credentials=credentials,
                           region=request.endpoint.signing_region, service=request.endpoint.signing_name,
                           s3=request.s3, payload_hash=request.payload_hash)
        retries = [f"attempt={attempt}"]
        if self.retry.mode != LEGACY or attempt > 1:
            # Legacy mode learns its maximum only when it first decides to retry.
            retries.append(f"max={self.retry.attempts()}")
        if context["ttl"]:
            retries.insert(0, f"ttl={context['ttl']}")
        headers["amz-sdk-invocation-id"] = context["invocation_id"]
        headers["amz-sdk-request"] = "; ".join(retries)
        headers["Accept-Encoding"] = "identity"  # what http.client sent under botocore, not httpx's gzip
        if not request.body and request.method not in ("GET", "HEAD", "OPTIONS"):
            headers["Content-Length"] = "0"  # awsrequest.py prepare_body; httpx sends none for no body
        try:
            sent = await self._send(request.method, request.url, headers, request.body)
        except AwsError as e:
            return _Outcome(error=e)
        context["ttl"] = self._ttl(sent)
        if sent.status < 300:
            return _Outcome(response=sent)
        try:
            return _Outcome(response=sent, parsed=parse_error(protocol, sent))
        except ResponseParserError as e:
            return _Outcome(error=e)

    async def _send(self, method: str, url: str, headers: Dict[str, str], body: bytes) -> Response:
        host = urlsplit(url).hostname or ""
        proxy = None if kirak_http.ON_WORKERS else _proxy_for(url, self._proxies)
        async with kirak_http.client(timeout=self._timeout, allowed_hosts=[host], transport=self._transport_for(proxy),
                               trust_env=False, client_class=_CallClient) as client:
            try:
                answer = await client.request(method, url, headers=headers, content=body)
            except httpx.TransportError as e:
                raise _transport_error(e, url, proxy) from e
            return Response(answer.status_code, answer.headers, answer.content)

    def _transport_for(self, proxy: Optional[str]) -> Optional[httpx.AsyncBaseTransport]:
        """Off Workers, botocore's proxy and certificates (certifi or the CA bundle, never
        SSL_CERT_FILE); on Workers kirak_http.client() sends through fetch()."""
        if self._transport is not None or kirak_http.ON_WORKERS:
            return self._transport
        # A pool's connections belong to the event loop that opened them.
        pools = self._transports.setdefault(asyncio.get_running_loop(), {})
        if proxy not in pools:
            context = ssl.create_default_context(cafile=self._ca_bundle or certifi.where())
            context.check_hostname = False  # as botocore's; urllib3 checks after the handshake
            context.sslobject_class = _HostnameCheckedSSLObject
            pools[proxy] = httpx.AsyncHTTPTransport(verify=context, proxy=proxy, trust_env=False)
        return pools[proxy]

    def _ttl(self, sent: Response) -> Optional[str]:
        """endpoint.py:149: the server's clock (from Date) plus the read timeout."""
        date = sent.headers.get("Date")
        if not date:
            return None
        try:
            server = email.utils.parsedate_to_datetime(date)
        except (TypeError, ValueError):
            return None
        return (server + timedelta(seconds=self._read_timeout)).strftime(TIMESTAMP_FORMAT)

    # ---- retries ------------------------------------------------------------------------------

    def _retry_delay(self, attempt: int, outcome: _Outcome, errors: ModeledErrors) -> Optional[float]:
        """Seconds to wait before the next attempt, or None for no retry. Marks MaxAttemptsReached
        as botocore does, which adds "(reached max retries: N)" to the error's text."""
        if self.retry.mode == LEGACY:
            return self._legacy_delay(attempt, outcome)
        under_max = attempt < self.retry.attempts()
        if not under_max and outcome.parsed is not None:
            outcome.parsed["ResponseMetadata"]["MaxAttemptsReached"] = True
        if not under_max or not self._retryable(outcome, errors):
            return None
        scale = _THROTTLING_SCALE if self._throttling(outcome, errors) else _NON_THROTTLING_SCALE
        delay = _random() * min(scale * 2 ** (attempt - 1), _MAX_BACKOFF)
        retry_after = self._retry_after(outcome)
        if retry_after is not None:
            return max(delay, min(retry_after, _RETRY_AFTER_MAX_ADDITIONAL + delay))
        return delay

    @staticmethod
    def _retry_after(outcome: _Outcome) -> Optional[float]:
        if outcome.response is None:
            return None
        value = outcome.response.headers.get(_RETRY_AFTER_HEADER)
        if value is None:
            return None
        try:
            seconds = int(value) / 1000.0
        except (ValueError, OverflowError):
            return None
        return seconds if seconds >= 0 else None

    @staticmethod
    def _retryable(outcome: _Outcome, errors: ModeledErrors) -> bool:
        code = outcome.code()
        status = outcome.response.status if outcome.response is not None else None
        if code in _TRANSIENT_CODES or status in _TRANSIENT_STATUSES:
            return True
        if isinstance(outcome.error, (ConnectionError, HTTPClientError)):
            return True
        if code in _THROTTLING_CODES:
            return True
        if status == 429 and code not in errors:
            return True
        return code is not None and errors.get(code) is not None

    @staticmethod
    def _throttling(outcome: _Outcome, errors: ModeledErrors) -> bool:
        """standard.py ThrottlingErrorDetector."""
        code = outcome.code()
        if code in _THROTTLING_CODES:
            return True
        if code is not None and errors.get(code) is not None:
            return bool(errors[code])
        return outcome.response is not None and outcome.response.status == 429 and code not in errors

    def _legacy_delay(self, attempt: int, outcome: _Outcome) -> Optional[float]:
        if not self._legacy_retryable(outcome):
            return None
        if attempt >= self.retry.attempts():
            if outcome.parsed is not None:
                outcome.parsed["ResponseMetadata"]["MaxAttemptsReached"] = True
            return None
        return _random() * 2 ** (attempt - 1)

    def _legacy_retryable(self, outcome: _Outcome) -> bool:
        if isinstance(outcome.error, (ConnectionError, ReadTimeoutError, ConnectionClosedError)):
            return True
        if outcome.response is None:
            return False
        status, code = outcome.response.status, outcome.code()
        if status in _LEGACY_STATUSES:
            return True
        if status != 400:
            return False
        return code in _LEGACY_THROTTLING_CODES or (self.service == "s3" and code in _LEGACY_S3_CODES)

    # ---- S3 region redirect -------------------------------------------------------------------

    async def _redirect_region(self, operation: str, bucket: str, outcome: _Outcome) -> Optional[str]:
        """utils.py S3RegionRedirectorv2.redirect_from_error: the bucket's region when the answer
        says the request went to the wrong one."""
        assert outcome.response is not None and outcome.parsed is not None
        error = outcome.parsed.get("Error", {})
        code = error.get("Code")
        head_bucket = operation == "HeadBucket" and code in ("301", "400") \
            and "x-amz-bucket-region" in outcome.response.headers
        wrong_region = head_bucket or (code == "AuthorizationHeaderMalformed" and "Region" in error) \
            or outcome.response.status in _REDIRECT_STATUSES or code == "PermanentRedirect" \
            or (code == "IllegalLocationConstraintException" and operation != "CreateBucket")
        if not wrong_region:
            return None
        region = outcome.response.headers.get("x-amz-bucket-region") or error.get("Region")
        if not region:
            region = await self._head_bucket_region(bucket)
        if region is not None:
            check_region(region)
        return region

    async def _head_bucket_region(self, bucket: str) -> Optional[str]:
        """get_bucket_region's last resort: HeadBucket, whose answer carries the region header."""
        endpoint = self.s3_endpoint(bucket)
        request = _Request("HEAD", join_url(endpoint.url, "/"), {}, b"", endpoint, s3=True)
        try:
            response = await self._call("HeadBucket", "rest-xml", request, _NO_ERRORS, bucket=bucket)
            headers = response.headers
        except ClientError as e:
            headers = e.response["ResponseMetadata"]["HTTPHeaders"]
        return headers.get("x-amz-bucket-region")

    def _redirect(self, request: _Request, bucket: str, region: str) -> _Request:
        """The same request to the bucket's endpoint in its region: the new host, the old path."""
        self._bucket_regions[bucket] = region
        endpoint = self.s3_endpoint(bucket)
        new, old = urlsplit(endpoint.url), urlsplit(request.url)
        url = urlunsplit((new.scheme, new.netloc, old.path, old.query, old.fragment))
        return replace(request, url=url, endpoint=endpoint)
