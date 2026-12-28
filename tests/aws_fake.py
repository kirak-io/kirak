# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A local stand-in for AWS, for the AWS contract tests.

The contract tests must pass on the boto3 providers and on Kirak's own AWS client alike, so they
talk to the providers only over HTTP: each provider is pointed at this server (endpoint_url, or the
AWS_ENDPOINT_URL_<SERVICE> variables both implementations honour) and the server records every
request, checks its SigV4 signature with the independent reference signer below, decodes S3's
aws-chunked uploads, and answers from a queue the test fills.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import threading
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlsplit

import pytest

ALGORITHM = "AWS4-HMAC-SHA256"
ACCESS_KEY = "AKIDEXAMPLE"
SECRET_KEY = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
# Signing names whose canonical path is the path as sent (S3); every other service normalises it.
S3_SIGNING_NAMES = ("s3",)


# --------------------------------------------------------------------------------------------
# Reference SigV4 (verification only; written from the AWS specification, independent of Kirak)
# --------------------------------------------------------------------------------------------

def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    key = _hmac(("AWS4" + secret).encode("utf-8"), date)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    return key


def _canonical_query(pairs: List[Tuple[str, str]]) -> str:
    encoded = sorted((quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in pairs)
    return "&".join(f"{k}={v}" for k, v in encoded)


def _canonical_path(path: str, service: str) -> str:
    if service in S3_SIGNING_NAMES:
        return path or "/"
    parts: List[str] = []
    for segment in (path or "/").split("/"):
        if segment == "..":
            if parts:
                parts.pop()
        elif segment not in ("", "."):
            parts.append(segment)
    normalised = "/" + "/".join(parts) + ("/" if path.endswith("/") and parts else "")
    return quote(normalised, safe="/~")


def _signature(secret: str, method: str, path: str, query: List[Tuple[str, str]], headers: Dict[str, str],
               signed_names: List[str], payload_hash: str, stamp: str, scope: str) -> str:
    date, region, service, _ = scope.split("/")
    canonical_headers = "".join(f"{n}:{' '.join(headers.get(n, '').split())}\n" for n in signed_names)
    canonical = "\n".join([method, _canonical_path(path, service), _canonical_query(query),
                           canonical_headers, ";".join(signed_names), payload_hash])
    to_sign = "\n".join([ALGORITHM, stamp, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    return hmac.new(_signing_key(secret, date, region, service), to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_presigned_url(url: str, secret: str = SECRET_KEY) -> Dict[str, Any]:
    """Check an S3 presigned GET URL: {"ok", "scope", "expires", "access_key", "token"}."""
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    params = dict(pairs)
    signature = params.get("X-Amz-Signature", "")
    access_key, scope = params["X-Amz-Credential"].split("/", 1)
    expected = _signature(secret, "GET", parts.path, [p for p in pairs if p[0] != "X-Amz-Signature"],
                          {"host": parts.netloc}, params["X-Amz-SignedHeaders"].split(";"), "UNSIGNED-PAYLOAD",
                          params["X-Amz-Date"], scope)
    return {"ok": hmac.compare_digest(expected, signature), "scope": scope, "expires": params.get("X-Amz-Expires"),
            "access_key": access_key, "token": params.get("X-Amz-Security-Token")}


# --------------------------------------------------------------------------------------------
# The server
# --------------------------------------------------------------------------------------------

@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: Dict[str, str] = field(default_factory=dict)
    # Close the connection without answering (a dropped connection on the client's side).
    drop: bool = False


@dataclass
class Received:
    method: str
    path: str
    query: List[Tuple[str, str]]
    headers: Dict[str, str]           # lower-case names
    raw_body: bytes                   # as sent, after HTTP chunked transfer decoding
    body: bytes                       # the payload: aws-chunked decoded when it was aws-chunked
    trailers: Dict[str, str]          # aws-chunked trailers (x-amz-checksum-crc32)
    access_key: Optional[str]
    scope: Optional[str]              # "<date>/<region>/<service>/aws4_request"
    signature_ok: Optional[bool]      # None when the request carried no SigV4 Authorization

    @property
    def region(self) -> Optional[str]:
        return self.scope.split("/")[1] if self.scope else None

    @property
    def service(self) -> Optional[str]:
        return self.scope.split("/")[2] if self.scope else None

    @property
    def params(self) -> Dict[str, str]:
        """Query parameters, and for a form POST (SES, SNS) the form fields too."""
        out = dict(self.query)
        if self.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            out.update(parse_qsl(self.body.decode("utf-8"), keep_blank_values=True))
        return out

    @property
    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def crc32_ok(self) -> bool:
        """The CRC32 checksum (an aws-chunked trailer over https, a header over http) matches the
        payload."""
        expected = base64.b64encode(zlib.crc32(self.body).to_bytes(4, "big")).decode()
        sent = self.trailers.get("x-amz-checksum-crc32") or self.headers.get("x-amz-checksum-crc32")
        return sent == expected


class FakeAws:
    """A threaded HTTP server on 127.0.0.1 that records requests and answers from a queue."""

    def __init__(self, secret: str = SECRET_KEY):
        self.secret = secret
        self.received: List[Received] = []
        self._queue: List[Reply] = []
        self._default: Callable[[Received], Reply] = lambda _r: Reply(200)
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def _serve(self) -> None:
                request = fake._read(self)
                with fake._lock:
                    fake.received.append(request)
                    reply = fake._queue.pop(0) if fake._queue else fake._default(request)
                if reply.drop:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(reply.body)))
                self.send_header("Date", datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT"))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(reply.body)

            do_GET = do_PUT = do_POST = do_DELETE = do_HEAD = _serve

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ---- lifecycle ----------------------------------------------------------------------------

    def start(self) -> "FakeAws":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    # ---- answers --------------------------------------------------------------------------------

    def reply(self, status: int = 200, body: Any = b"", headers: Optional[Dict[str, str]] = None, *,
              drop: bool = False) -> None:
        """Queue the answer to the next request. A dict or list body is sent as JSON."""
        headers = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            body = body.encode()
        self._queue.append(Reply(status, body, headers, drop))

    def default(self, fn: Callable[[Received], Reply]) -> None:
        """The answer when the queue is empty (default: 200, empty body)."""
        self._default = fn

    @property
    def pending(self) -> int:
        return len(self._queue)

    # ---- reading ------------------------------------------------------------------------------

    def _read(self, handler: BaseHTTPRequestHandler) -> Received:
        headers = {k.lower(): v for k, v in handler.headers.items()}
        raw = _read_body(handler, headers)
        body, trailers = raw, {}
        if "aws-chunked" in headers.get("content-encoding", ""):
            body, trailers = _decode_aws_chunked(raw)
        parts = urlsplit(handler.path)
        query = parse_qsl(parts.query, keep_blank_values=True)
        access_key = scope = signature_ok = None
        auth = headers.get("authorization", "")
        if auth.startswith(ALGORITHM):
            fields = dict(item.strip().split("=", 1) for item in auth[len(ALGORITHM):].split(","))
            access_key, scope = fields["Credential"].split("/", 1)
            names = fields["SignedHeaders"].split(";")
            service = scope.split("/")[2]
            payload_hash = headers.get("x-amz-content-sha256") or hashlib.sha256(raw).hexdigest()
            if service not in S3_SIGNING_NAMES and "x-amz-content-sha256" not in names:
                payload_hash = hashlib.sha256(raw).hexdigest()
            expected = _signature(self.secret, handler.command, parts.path, query, headers, names, payload_hash,
                                  headers.get("x-amz-date", ""), scope)
            signature_ok = hmac.compare_digest(expected, fields["Signature"])
            # A signed payload hash must also be the hash of what arrived.
            declared = headers.get("x-amz-content-sha256", "")
            if len(declared) == 64 and declared != hashlib.sha256(raw).hexdigest():
                signature_ok = False
        return Received(handler.command, parts.path, query, headers, raw, body, trailers, access_key, scope,
                        signature_ok)


def _read_body(handler: BaseHTTPRequestHandler, headers: Dict[str, str]) -> bytes:
    if "chunked" in headers.get("transfer-encoding", "").lower():
        out = bytearray()
        while True:
            size = int(handler.rfile.readline().split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while handler.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                return bytes(out)
            out += handler.rfile.read(size)
            handler.rfile.readline()
    length = int(headers.get("content-length") or 0)
    return handler.rfile.read(length) if length else b""


def _decode_aws_chunked(raw: bytes) -> Tuple[bytes, Dict[str, str]]:
    """<hex size>\\r\\n<data>\\r\\n ... 0\\r\\n<trailer lines>\\r\\n -> (payload, trailers)."""
    out = bytearray()
    pos = 0
    while True:
        end = raw.index(b"\r\n", pos)
        size = int(raw[pos:end].split(b";")[0], 16)
        pos = end + 2
        if size == 0:
            break
        out += raw[pos:pos + size]
        pos += size + 2
    trailers: Dict[str, str] = {}
    for line in raw[pos:].split(b"\r\n"):
        if b":" in line:
            name, value = line.split(b":", 1)
            trailers[name.decode().strip().lower()] = value.decode().strip()
    return bytes(out), trailers


def closed_port_url() -> str:
    """A URL on 127.0.0.1 where nothing listens: the connection is refused."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


# --------------------------------------------------------------------------------------------
# AWS reply bodies (shapes as AWS sends them)
# --------------------------------------------------------------------------------------------

def s3_error(code: str, message: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{code}</Code><Message>{message}</Message></Error>'


def s3_list(keys: List[Tuple[str, int, str]], *, prefix: str = "", next_token: Optional[str] = None) -> str:
    """ListObjectsV2 with encoding-type=url: keys are given already URL-encoded."""
    contents = "".join(f"<Contents><Key>{k}</Key><LastModified>{m}</LastModified><Size>{s}</Size></Contents>"
                       for k, s, m in keys)
    truncated = "true" if next_token else "false"
    token = f"<NextContinuationToken>{next_token}</NextContinuationToken>" if next_token else ""
    return ('<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>b</Name><Prefix>{prefix}</Prefix><KeyCount>{len(keys)}</KeyCount><MaxKeys>1000</MaxKeys>"
            f"<EncodingType>url</EncodingType><IsTruncated>{truncated}</IsTruncated>{token}{contents}</ListBucketResult>")


def query_error(namespace: str, code: str, message: str, kind: str = "Sender") -> str:
    return (f'<ErrorResponse xmlns="{namespace}"><Error><Type>{kind}</Type><Code>{code}</Code>'
            f"<Message>{message}</Message></Error><RequestId>req-1</RequestId></ErrorResponse>")


SES_NS = "http://ses.amazonaws.com/doc/2010-12-01/"
SNS_NS = "http://sns.amazonaws.com/doc/2010-03-31/"


def ses_send_ok(message_id: str) -> str:
    return (f'<SendRawEmailResponse xmlns="{SES_NS}"><SendRawEmailResult><MessageId>{message_id}</MessageId>'
            "</SendRawEmailResult><ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></SendRawEmailResponse>")


def ses_quota(daily: float) -> str:
    return (f'<GetSendQuotaResponse xmlns="{SES_NS}"><GetSendQuotaResult><SentLast24Hours>0.0</SentLast24Hours>'
            f"<Max24HourSend>{daily}</Max24HourSend><MaxSendRate>1.0</MaxSendRate></GetSendQuotaResult>"
            "</GetSendQuotaResponse>")


def sns_publish_ok(message_id: str) -> str:
    return (f'<PublishResponse xmlns="{SNS_NS}"><PublishResult><MessageId>{message_id}</MessageId></PublishResult>'
            "<ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></PublishResponse>")


def sns_sandbox(in_sandbox: bool) -> str:
    return (f'<GetSMSSandboxAccountStatusResponse xmlns="{SNS_NS}"><GetSMSSandboxAccountStatusResult>'
            f"<IsInSandbox>{'true' if in_sandbox else 'false'}</IsInSandbox></GetSMSSandboxAccountStatusResult>"
            "</GetSMSSandboxAccountStatusResponse>")


def json_error(code: str, message: str, status: int) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """A REST-JSON error (S3 Vectors) as (status, body, headers)."""
    return status, {"message": message}, {"x-amzn-ErrorType": f"{code}:http://internal.amazon.com/coral/"}


# --------------------------------------------------------------------------------------------
# Fixtures (made available to every test by tests/conftest.py)
# --------------------------------------------------------------------------------------------

# Variables that would steer either client away from the test's setup.
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


@pytest.fixture
def aws_env(monkeypatch, tmp_path):
    """No AWS setting from the machine: no AWS_* variable, no ~/.aws file, no boto config, no
    instance metadata, no proxy. Tests set what they need on top."""
    for name in list(os.environ):
        if name.startswith("AWS_") or name in _PROXY_VARS:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("BOTO_CONFIG", str(tmp_path / "no-boto-config"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    _reset_process_caches()
    yield monkeypatch
    _reset_process_caches()


def _reset_process_caches() -> None:
    """Both clients keep resolved credentials for the life of the process (boto3 in its default
    session); a test must not see the keys another test's environment produced."""
    import sys
    boto3 = sys.modules.get("boto3")
    if boto3 is not None:
        boto3.DEFAULT_SESSION = None
    ours = sys.modules.get("kirak.core.aws_credentials")
    if ours is not None:
        ours.reset()


@pytest.fixture
def fake_aws(aws_env):
    """The server; fake_aws.env is the test's monkeypatch, for setting variables safely."""
    server = FakeAws().start()
    server.env = aws_env
    try:
        yield server
    finally:
        server.stop()


class MockAws:
    """Answers an AwsClient through httpx.MockTransport: the requests it got, and canned answers
    (status, headers, body) in order; 200 with no body once they run out."""

    def __init__(self, answers=()):
        self.requests = []
        self.answers = list(answers)

    def handler(self, request):
        import httpx

        self.requests.append(request)
        status, headers, body = self.answers.pop(0) if self.answers else (200, {}, b"")
        return httpx.Response(status, headers=headers, content=body.encode() if isinstance(body, str) else body)


def mock_client(client, answers=()) -> MockAws:
    """Send client's requests to a MockAws instead of the network."""
    import httpx

    mock = MockAws(answers)
    client._transport = httpx.MockTransport(mock.handler)
    return mock


def s3_listing(keys, *, truncated=False, token=None, modified="2026-09-01T00:00:00.000Z") -> str:
    """A ListObjectsV2 answer with encoding-type=url, as S3 gives it."""
    from urllib.parse import quote

    contents = "".join(f"<Contents><Key>{quote(k)}</Key><LastModified>{modified}</LastModified><Size>{size}</Size>"
                       f"</Contents>" for k, size in keys)
    next_token = f"<NextContinuationToken>{token}</NextContinuationToken>" if token else ""
    return (f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>b</Name>'
            f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>{next_token}"
            f"<EncodingType>url</EncodingType>{contents}</ListBucketResult>")

class _Any:
    def __eq__(self, other):
        return True

    def __repr__(self):
        return "ANY"


ANY = _Any()


class JsonStub:
    """botocore's Stubber for Kirak's REST-JSON client (S3 Vectors): each call must be the next
    queued operation (POST /<Operation>) with exactly the queued parameters (ANY matches any
    value). A queued error answers every retry of its call. Retry delays are skipped."""

    def __init__(self, client):
        self._client = client
        self._queue = []
        self._sticky = None

    def add_response(self, operation, response, expected_params=None):
        self._queue.append((_api_name(operation), expected_params, 200, response, False))

    def add_client_error(self, operation, service_error_code="", service_message="", http_status_code=400):
        body = {"__type": service_error_code, "message": service_message}
        self._queue.append((_api_name(operation), None, http_status_code, body, True))

    def assert_no_pending_responses(self):
        assert not self._queue, f"responses not used: {[q[0] for q in self._queue]}"

    def _handle(self, request):
        import json


        operation = request.url.path.lstrip("/")
        if self._sticky and self._sticky[0] == operation:
            _, _, status, body, _ = self._sticky
            return _json_response(status, body)
        assert self._queue, f"unexpected call: {operation}"
        entry = self._queue.pop(0)
        expected, params, status, body, sticky = entry
        self._sticky = entry if sticky else None
        assert operation == expected, f"expected {expected}, got {operation}"
        if params is not None:
            assert json.loads(request.content) == params
        return _json_response(status, body)

    def __enter__(self):
        import httpx

        from kirak.core import aws

        async def no_sleep(_):
            return None

        self._saved_sleep = aws._sleep
        aws._sleep = no_sleep
        self._client._transport = httpx.MockTransport(self._handle)
        return self

    def __exit__(self, *exc):
        from kirak.core import aws

        aws._sleep = self._saved_sleep
        return False

def _api_name(operation):
    """boto3's method name (get_vector_bucket) as the API's (GetVectorBucket)."""
    return "".join(part.capitalize() for part in operation.split("_"))


def _json_response(status, body):
    import json
    from datetime import datetime

    import httpx

    text = json.dumps(body, default=lambda v: v.timestamp() if isinstance(v, datetime) else str(v))
    return httpx.Response(status, content=text.encode(), headers={"Content-Type": "application/json"})
