# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Parity of kirak.core.aws's client with botocore 1.44.18, with a
failure-injection table: the same sequence of answers goes to a boto3 client (through a
before-send handler) and to ours (through httpx.MockTransport). The requests made, the waits
between them, the retry headers and the final result or error must be the same.

botocore's side is frozen in tests/aws_fixtures/client.json.gz (tests/aws_frozen.py says how to
record it again); replaying it needs no botocore.
"""
import asyncio
from urllib.parse import urlsplit

import httpx
import pytest

from kirak.core import aws
from tests.aws_frozen import Frozen

BOTOCORE = Frozen("client")

KEYS = aws.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
RANDOM = 0.5
SES_NS = 'xmlns="http://ses.amazonaws.com/doc/2010-12-01/"'
SES_OK = (200, {}, f"<SendRawEmailResponse {SES_NS}><SendRawEmailResult><MessageId>m-1</MessageId>"
                   "</SendRawEmailResult><ResponseMetadata><RequestId>r-1</RequestId></ResponseMetadata>"
                   "</SendRawEmailResponse>")
S3_LIST_OK = (200, {"x-amz-request-id": "r"}, '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                                             "<Name>kirak-bucket</Name><KeyCount>0</KeyCount></ListBucketResult>")
VECTORS_OK = (200, {"Content-Type": "application/json"}, '{"index": {"indexName": "idx"}}')
# Modeled errors as the providers will pass them (botocore's service models).
SES_ERRORS = dict.fromkeys(("MessageRejected", "MailFromDomainNotVerifiedException", "ConfigurationSetDoesNotExist", "ConfigurationSetSendingPausedException", "AccountSendingPausedException"))
S3_LIST_ERRORS = {"NoSuchBucket": None}
VECTORS_ERRORS = {"ValidationException": None, "ServiceUnavailableException": False,
                  "TooManyRequestsException": True, "InternalServerException": False,
                  "AccessDeniedException": None, "RequestTimeoutException": False, "NotFoundException": None}


def query_error(code, message, status=400, kind="Sender"):
    return (status, {}, f"<ErrorResponse {SES_NS}><Error><Type>{kind}</Type><Code>{code}</Code>"
                        f"<Message>{message}</Message></Error><RequestId>req-1</RequestId></ErrorResponse>")


def s3_error(code, message, status, headers=None, extra=""):
    return (status, {"x-amz-request-id": "rid", "x-amz-id-2": "hid", **(headers or {})},
            f"<Error><Code>{code}</Code><Message>{message}</Message>{extra}<RequestId>rid</RequestId></Error>")


def json_error(code, message, status, header=False):
    if header:
        return (status, {"x-amzn-errortype": f"{code}:http://internal", "x-amzn-requestid": "rid"},
                f'{{"message": "{message}"}}')
    return (status, {"x-amzn-requestid": "rid"}, f'{{"__type": "com.amazon#{code}", "Message": "{message}"}}')


# --------------------------------------------------------------------------------------------
# The two sides
# --------------------------------------------------------------------------------------------

def _botocore_error(name, url):
    import botocore.exceptions as bx

    return {"connect": lambda: bx.EndpointConnectionError(endpoint_url=url, error="refused"),
            "connect_timeout": lambda: bx.ConnectTimeoutError(endpoint_url=url, error="timed out"),
            "read_timeout": lambda: bx.ReadTimeoutError(endpoint_url=url, error="timed out"),
            "closed": lambda: bx.ConnectionClosedError(endpoint_url=url, error="reset")}[name]()


HTTPX_ERRORS = {
    "connect": lambda request: httpx.ConnectError("refused", request=request),
    "connect_timeout": lambda request: httpx.ConnectTimeout("timed out", request=request),
    "read_timeout": lambda request: httpx.ReadTimeout("timed out", request=request),
    "closed": lambda request: httpx.RemoteProtocolError("reset", request=request),
}


class _Raw:
    def __init__(self, body: bytes):
        self._body = body

    def stream(self, **_):
        yield self._body


def _seen(method, url, headers):
    """What a request is compared by: method, host and path, signing scope, retry header."""
    headers = {k.lower(): v for k, v in headers.items()}
    auth = headers.get("authorization", "")
    scope = auth.split("Credential=", 1)[1].split(",", 1)[0].split("/")[2:4] if auth else None
    parts = urlsplit(url)
    return method, parts.hostname, parts.path, scope, headers.get("amz-sdk-request")


def run_botocore(service, region, op, params, answers, config=None, calls=1):
    import boto3
    import botocore.exceptions as bx
    import botocore.retries.standard
    from botocore.awsrequest import AWSResponse

    sent, waits = [], []
    queue = list(answers)

    def before_send(request, **_):
        headers = {k: (v.decode() if isinstance(v, bytes) else v) for k, v in request.headers.items()}
        sent.append(_seen(request.method, request.url, headers))
        answer = queue.pop(0)
        if isinstance(answer, str):
            raise _botocore_error(answer, request.url)
        status, headers, body = answer
        return AWSResponse(request.url, status, headers, _Raw(body.encode()))

    outcomes = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("botocore.endpoint.time.sleep", waits.append)
        mp.setattr(botocore.retries.standard.ExponentialBackoff.__init__, "__defaults__",
                   (20, lambda: RANDOM, None, None))
        mp.setattr("botocore.retryhandler.random.random", lambda: RANDOM)
        client = boto3.client(service, region_name=region, aws_access_key_id=KEYS.access_key,
                              aws_secret_access_key=KEYS.secret_key, config=config)
        client.meta.events.register("before-send", before_send)
        for _ in range(calls):
            try:
                getattr(client, op)(**params)
                outcomes.append("ok")
            except bx.ClientError as e:
                # botocore raises a subclass named after the code; Kirak only catches ClientError
                outcomes.append(("ClientError", str(e)))
            except Exception as e:  # noqa: BLE001 - compared by class name and text
                outcomes.append((type(e).__name__, str(e)))
    return sent, [round(w, 6) for w in waits], outcomes


def run_ours(service, region, call, answers, retry=aws.RetryPolicy(), calls=1):
    sent, waits = [], []
    queue = list(answers)

    def handler(request: httpx.Request):
        sent.append(_seen(request.method, str(request.url), dict(request.headers)))
        answer = queue.pop(0)
        if isinstance(answer, str):
            raise HTTPX_ERRORS[answer](request)
        status, headers, body = answer
        return httpx.Response(status, headers=headers, content=body.encode())

    async def credentials():
        return KEYS

    async def sleep(seconds):
        waits.append(seconds)

    client = aws.AwsClient(service, region, credentials, retry=retry, transport=httpx.MockTransport(handler))
    outcomes = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(aws, "_sleep", sleep)
        mp.setattr(aws, "_random", lambda: RANDOM)
        for _ in range(calls):
            try:
                asyncio.run(call(client))
                outcomes.append("ok")
            except Exception as e:  # noqa: BLE001 - compared by class name and text
                outcomes.append((type(e).__name__, str(e)))
    return sent, [round(w, 6) for w in waits], outcomes



# --------------------------------------------------------------------------------------------
# Cases
# --------------------------------------------------------------------------------------------

def _ses(client):
    return client.query("SendRawEmail", "2010-12-01", [("RawMessage.Data", "eA==")], errors=SES_ERRORS)


def _s3_list(client):
    return client.s3("ListObjectsV2", "GET", "kirak-bucket", query=[("list-type", "2"), ("encoding-type", "url")], errors=S3_LIST_ERRORS)


def _vectors(client):
    return client.rest_json("GetIndex", "/GetIndex", {"vectorBucketName": "vbk", "indexName": "idx"},
                            errors=VECTORS_ERRORS)


SES = ("ses", "eu-west-2", "send_raw_email", {"RawMessage": {"Data": b"x"}}, _ses)
S3 = ("s3", "eu-west-2", "list_objects_v2", {"Bucket": "kirak-bucket"}, _s3_list)
VECTORS = ("s3vectors", "eu-west-2", "get_index", {"vectorBucketName": "vbk", "indexName": "idx"}, _vectors)

CASES = {
    # SES / SNS (Query)
    "ses-ok": (SES, [SES_OK]),
    "ses-rejected": (SES, [query_error("MessageRejected", "Email address is not verified.")]),
    "ses-throttled-then-ok": (SES, [query_error("Throttling", "Rate exceeded"), SES_OK]),
    "ses-throttled-out": (SES, [query_error("Throttling", "Rate exceeded")] * 3),
    "ses-500-empty": (SES, [(500, {}, "")] * 3),
    "ses-503-html": (SES, [(503, {}, "<html><body>busy</body></html>")] * 3),
    "ses-502-then-ok": (SES, [(502, {}, ""), SES_OK]),
    "ses-429-empty": (SES, [(429, {}, "")] * 3),
    "ses-403-empty": (SES, [(403, {}, "")]),
    "ses-400-html": (SES, [(400, {}, "<html>bad</html>")]),
    "ses-400-not-xml": (SES, [(400, {}, "not xml")]),
    "ses-connect": (SES, ["connect"] * 3),
    "ses-connect-then-ok": (SES, ["connect", SES_OK]),
    "ses-connect-timeout": (SES, ["connect_timeout"] * 3),
    "ses-read-timeout": (SES, ["read_timeout"] * 3),
    "ses-closed": (SES, ["closed", "closed", SES_OK]),
    "ses-error-no-message": (SES, [(400, {}, f"<ErrorResponse {SES_NS}><Error><Code>X</Code></Error></ErrorResponse>")]),
    "ses-500-xml-then-rejected": (SES, [query_error("InternalFailure", "oops", 500),
                                        query_error("MessageRejected", "no")]),
    "ses-500-then-rejected-at-max": (SES, [query_error("InternalFailure", "oops", 500)] * 2
                                     + [query_error("MessageRejected", "no")]),
    # S3 (REST-XML)
    "s3-ok": (S3, [S3_LIST_OK]),
    "s3-no-such-bucket": (S3, [s3_error("NoSuchBucket", "The specified bucket does not exist", 404)]),
    "s3-slow-down": (S3, [s3_error("SlowDown", "Please reduce your request rate.", 503)] * 3),
    "s3-request-timeout": (S3, [s3_error("RequestTimeout", "Idle", 400), S3_LIST_OK]),
    "s3-403-empty": (S3, [(403, {"x-amz-request-id": "rid"}, "")]),
    "s3-404-empty-no-id": (S3, [(404, {}, "")]),
    "s3-400-html": (S3, [(400, {}, "<html>proxy</html>")]),
    "s3-error-without-request-id-header": (S3, [(403, {}, "<Error><Code>AccessDenied</Code>"
                                                          "<Message>Access Denied</Message></Error>")]),
    "s3-redirect-header": (S3, [s3_error("PermanentRedirect", "Use the right endpoint", 301,
                                         {"x-amz-bucket-region": "us-west-2"}), S3_LIST_OK]),
    "s3-redirect-auth-region": (S3, [s3_error("AuthorizationHeaderMalformed", "wrong region", 400,
                                              extra="<Region>ap-south-1</Region>"), S3_LIST_OK]),
    "s3-redirect-head": (S3, [s3_error("PermanentRedirect", "Use the right endpoint", 301),
                              (301, {"x-amz-bucket-region": "eu-central-1"}, ""),
                              (200, {"x-amz-bucket-region": "eu-central-1"}, ""), S3_LIST_OK]),
    "s3-redirect-head-no-region": (S3, [s3_error("PermanentRedirect", "Use the right endpoint", 301),
                                        (403, {}, "")]),
    "s3-redirect-once": (S3, [s3_error("PermanentRedirect", "x", 301, {"x-amz-bucket-region": "us-west-2"}),
                              s3_error("PermanentRedirect", "x", 301, {"x-amz-bucket-region": "us-east-2"})]),
    "s3-redirect-then-500s": (S3, [s3_error("PermanentRedirect", "x", 301, {"x-amz-bucket-region": "us-west-2"})]
                              + [(500, {}, "")] * 3),
    "s3-illegal-location": (S3, [s3_error("IllegalLocationConstraintException", "opt-in", 400,
                                          {"x-amz-bucket-region": "me-south-1"}), S3_LIST_OK]),
    "s3-connect": (S3, ["connect"] * 3),
    # S3 Vectors (REST-JSON), max_attempts=3 -> 4 attempts
    "vectors-ok": (VECTORS, [VECTORS_OK]),
    "vectors-not-found": (VECTORS, [json_error("NotFoundException", "no index", 404)]),
    "vectors-header-code": (VECTORS, [json_error("ConflictException", "exists", 409, header=True)]),
    "vectors-unavailable": (VECTORS, [json_error("ServiceUnavailableException", "busy", 503)] * 4),
    "vectors-too-many": (VECTORS, [json_error("TooManyRequestsException", "slow", 429)] * 2 + [VECTORS_OK]),
    "vectors-internal": (VECTORS, [json_error("InternalServerException", "boom", 500)] * 4),
    "vectors-request-timeout": (VECTORS, [json_error("RequestTimeoutException", "t", 408), VECTORS_OK]),
    "vectors-429-unmodeled": (VECTORS, [(429, {}, "")] * 4),
    "vectors-not-json": (VECTORS, [(400, {}, "oops")]),
    "vectors-empty-400": (VECTORS, [(400, {}, "")]),
    "vectors-code-field": (VECTORS, [(400, {}, '{"code": "ValidationException", "message": "bad"}')]),
    "vectors-connect-timeout": (VECTORS, ["connect_timeout"] * 4),
}
CASES["ses-retry-after"] = (SES, [(400, {"x-amz-retry-after": "1500"}, query_error("Throttling", "x")[2]), SES_OK])


def _botocore_config(service, mode=None):
    from botocore.config import Config

    if service == "s3":
        return Config(signature_version="s3v4", retries={"mode": mode} if mode else None)
    if service == "s3vectors":
        return Config(retries={"mode": mode or "standard", "max_attempts": 3})
    return Config(retries={"mode": mode}) if mode else None


def _policy(service, mode="standard"):
    return aws.RetryPolicy(mode, 4 if service == "s3vectors" else None)


@pytest.mark.parametrize("name", sorted(CASES))
def test_answers(name, aws_env):
    (service, region, op, params, call), answers = CASES[name]
    theirs = BOTOCORE.value(lambda: run_botocore(service, region, op, params, answers, _botocore_config(service)))
    ours = run_ours(service, region, call, answers, _policy(service))
    assert ours == theirs


LEGACY_CASES = ["ses-throttled-out", "ses-500-empty", "ses-429-empty", "ses-connect", "ses-closed",
                "s3-slow-down", "s3-request-timeout", "vectors-unavailable", "vectors-too-many",
                "vectors-429-unmodeled", "ses-read-timeout", "ses-500-then-rejected-at-max"]


@pytest.mark.parametrize("name", LEGACY_CASES)
def test_legacy_mode(name, aws_env):
    (service, region, op, params, call), answers = CASES[name]
    answers = list(answers) + [answers[-1]] * 3  # legacy makes up to 5 attempts
    theirs = BOTOCORE.value(lambda: run_botocore(service, region, op, params, answers,
                                                 _botocore_config(service, "legacy")))
    ours = run_ours(service, region, call, answers, _policy(service, "legacy") if service == "s3vectors"
                    else aws.RetryPolicy("legacy"))
    assert ours == theirs


def test_retry_quota_runs_out_across_calls(aws_env):
    """500 capacity, 14 a retry: after 17 failing calls the next ones are not retried."""
    service, region, op, params, call = SES
    answers = [(500, {}, "")] * 200
    theirs = BOTOCORE.value(lambda: run_botocore(service, region, op, params, answers, None, calls=25))
    ours = run_ours(service, region, call, answers, calls=25)
    assert ours == theirs
    assert len(theirs[0]) < 75



@pytest.mark.parametrize("name", ["ses-500-empty", "s3-slow-down"])
def test_retry_header_has_the_server_clock(name, aws_env):
    """With a Date header, later attempts carry ttl= (endpoint.py:149)."""
    (service, region, op, params, call), answers = CASES[name]
    dated = [(s, {**h, "Date": "Fri, 04 Dec 2026 10:00:00 GMT"}, b) for s, h, b in answers]
    theirs = BOTOCORE.value(lambda: run_botocore(service, region, op, params, dated, _botocore_config(service)))
    ours = run_ours(service, region, call, dated, _policy(service))
    assert [s[4] for s in ours[0]] == [s[4] for s in theirs[0]]


# --------------------------------------------------------------------------------------------
# Parameter validation, missing credentials, transport errors
# --------------------------------------------------------------------------------------------

VALIDATION = [
    ("s3", "put_object", {"Bucket": "kirak-bucket", "Key": "", "Body": b"x"},
     lambda: aws.validate(aws.too_short("Key", "", 1))),
    ("s3vectors", "query_vectors", {"vectorBucketName": "vb", "indexName": "ix", "topK": 0,
                                    "queryVector": {"float32": [1.0]}},
     lambda: aws.validate(aws.too_short("vectorBucketName", "vb", 3), aws.too_short("indexName", "ix", 3),
                          aws.too_small("topK", 0, 1))),
    ("s3vectors", "put_vectors", {"vectorBucketName": "vbk", "indexName": "idx", "vectors": []},
     lambda: aws.validate(aws.too_short("vectors", [], 1))),
    ("sns", "publish", {"PhoneNumber": "+15550100"},
     lambda: aws.validate(aws.missing("input", "Message", None))),
]


@pytest.mark.parametrize("service,op,params,ours", VALIDATION)
def test_parameter_validation_texts(service, op, params, ours, aws_env):
    def theirs():
        import boto3
        import botocore.exceptions as bx

        client = boto3.client(service, region_name="eu-west-2", aws_access_key_id="a", aws_secret_access_key="b")
        with pytest.raises(bx.ParamValidationError) as raised:
            getattr(client, op)(**params)
        return str(raised.value)

    with pytest.raises(aws.ParamValidationError) as mine:
        ours()
    assert str(mine.value) == BOTOCORE.value(theirs)


def test_no_credentials(aws_env):
    async def none():
        return None

    client = aws.AwsClient("ses", "eu-west-2", none, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(aws.NoCredentialsError, match="^Unable to locate credentials$"):
        asyncio.run(_ses(client))


def test_concurrent_calls_keep_the_shared_transport_open(aws_env):
    # With many uploads at once, each call's httpx client closed the shared pool on
    # exit, cutting the calls still in flight (ClosedResourceError -> ConnectionClosedError).
    class Pool(httpx.AsyncBaseTransport):
        closed = 0

        async def handle_async_request(self, request):
            await asyncio.sleep(0.01)
            return httpx.Response(200)

        async def aclose(self):
            Pool.closed += 1

    async def keys():
        return aws.Credentials("AKIDEXAMPLE", "secret")

    async def calls():
        client = aws.AwsClient("s3", "us-east-1", keys, transport=Pool())
        await asyncio.gather(*(client.s3("PutObject", "PUT", "bucket", f"k{i}", body=b"x") for i in range(5)))

    asyncio.run(calls())
    assert Pool.closed == 0


def test_a_presigned_url_after_a_redirect_signs_for_the_clients_region(aws_env):
    # botocore takes the redirected region for the host (redirect_from_cache) but signs
    # for the client's own (signers.py:823), so the URL is refused; it was signed for the bucket's.
    async def keys():
        return aws.Credentials("AKIDEXAMPLE", "secret")

    client = aws.AwsClient("s3", "eu-west-2", keys)
    before = client.s3_endpoint("bucket", presign=True)
    client._bucket_regions["bucket"] = "us-east-1"
    after = client.s3_endpoint("bucket", presign=True)
    assert (before.url, after.url) == ("https://bucket.s3.amazonaws.com", "https://bucket.s3.amazonaws.com")
    assert (before.signing_region, after.signing_region) == ("eu-west-2", "eu-west-2")


def test_the_pool_is_per_event_loop(aws_env):
    async def keys():
        return aws.Credentials("AKIDEXAMPLE", "secret")

    client = aws.AwsClient("s3", "us-east-1", keys)

    async def pool():
        return client._transport_for(None)

    first, again, other = asyncio.run(pool()), None, None
    loop = asyncio.new_event_loop()
    try:
        other = loop.run_until_complete(pool())
        again = loop.run_until_complete(pool())
    finally:
        loop.close()
    assert other is again and other is not first


def test_transport_errors_keep_botocores_classes():
    request = httpx.Request("GET", "https://h.example/?a=1")
    url = str(request.url)
    ssl_error = httpx.ConnectError("bad cert", request=request)
    ssl_error.__cause__ = __import__("ssl").SSLCertVerificationError("certificate verify failed")
    cases = [
        (ssl_error, aws.SSLError, f"SSL validation failed for {url} bad cert"),
        (httpx.ProxyError("no", request=request), aws.ProxyConnectionError,
         'Failed to connect to proxy URL: "http://***:***@proxy:3128"'),
        (httpx.WriteTimeout("t", request=request), aws.ReadTimeoutError, f'Read timeout on endpoint URL: "{url}"'),
        (httpx.ReadError("reset", request=request), aws.ConnectionClosedError,
         f'Connection was closed before we received a valid response from endpoint URL: "{url}".'),
        (httpx.UnsupportedProtocol("ftp", request=request), aws.HTTPClientError,
         "An HTTP Client raised an unhandled exception: ftp"),
    ]
    for error, cls, text in cases:
        mapped = aws._transport_error(error, url, "http://user:pw@proxy:3128")
        assert type(mapped) is cls and str(mapped) == text
    assert not issubclass(aws.ConnectTimeoutError, aws.EndpointConnectionError)


def test_os_error_classes_as_botocores():
    # botocore's take requests' exceptions as a second base (IOError), so code catching OSError,
    # such as check()'s "Could not connect" branch, catches exactly these four.
    os_errors = {"ConnectTimeoutError", "ProxyConnectionError", "SSLError", "ReadTimeoutError"}
    names = ("ConnectionError", "EndpointConnectionError", "ConnectTimeoutError", "ProxyConnectionError",
             "SSLError", "HTTPClientError", "ReadTimeoutError", "ConnectionClosedError")

    def theirs():
        import botocore.exceptions as bx

        return {name: issubclass(getattr(bx, name), OSError) for name in names}

    botocore = BOTOCORE.value(theirs)
    for name in names:
        assert issubclass(getattr(aws, name), OSError) == (name in os_errors), name
        assert issubclass(getattr(aws, name), OSError) == botocore[name], name


HOSTNAME_CASES = [
    ({"subjectAltName": (("DNS", "localhost.localstack.cloud"), ("DNS", "*.s3.localhost.localstack.cloud"))},
     "localstack"),
    ({"subjectAltName": (("DNS", "*.example.com"),)}, "a.example.com"),
    ({"subjectAltName": (("DNS", "*.example.com"),)}, "a.b.example.com"),
    ({"subjectAltName": (("DNS", "f*.example.com"),)}, "foo.example.com"),
    ({"subjectAltName": (("DNS", "**.example.com"),)}, "a.example.com"),
    ({"subjectAltName": (("DNS", "xn--*.example.com"),)}, "xn--a.example.com"),
    ({"subjectAltName": (("DNS", "EXAMPLE.com"),)}, "example.COM"),
    ({"subjectAltName": (("DNS", "example.com"),)}, "other.com"),
    ({"subjectAltName": (("IP Address", "10.0.0.1"),)}, "10.0.0.1"),
    ({"subjectAltName": (("IP Address", "10.0.0.1"), ("DNS", "x.com"))}, "10.0.0.2"),
    ({"subjectAltName": (("IP Address", "::1\n"),)}, "0:0:0:0:0:0:0:1"),
    ({"subjectAltName": (("DNS", "10.0.0.1"),)}, "10.0.0.1"),
    ({"subject": ((("commonName", "cn.example.com"),),)}, "cn.example.com"),
    ({"subject": ((("commonName", "cn.example.com"),),)}, "other.example.com"),
    ({"subject": ((("commonName", "cn.example.com"),),)}, "10.0.0.1"),
    ({"subject": ((("organizationName", "x"),),)}, "a.com"),
]


@pytest.mark.parametrize("case", range(len(HOSTNAME_CASES)))
def test_hostname_check_matches_urllib3(case):
    cert, hostname = HOSTNAME_CASES[case]

    def outcome(check):
        try:
            check(cert, hostname)
        except ValueError as e:  # ssl.CertificateError and urllib3's are ValueErrors
            return ("error", str(e))
        return "ok"

    def theirs():
        from urllib3.util.ssl_match_hostname import match_hostname

        return outcome(lambda c, h: match_hostname(c, h, hostname_checks_common_name=True))

    assert outcome(aws._match_hostname) == BOTOCORE.value(theirs)


@pytest.mark.parametrize("proxy", [None, "http://mitm:8080"])
def test_a_certificate_failure_wrapped_by_httpcore_is_an_ssl_error(proxy):
    # httpx's ConnectError comes from httpcore's, which comes from the ssl error: the check must
    # follow the chain. Regression with a TLS-intercepting proxy (it was EndpointConnectionError,
    # or ProxyConnectionError through the proxy).
    import ssl

    request = httpx.Request("POST", "https://localstack:4566/")
    text = "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate"
    error = httpx.ConnectError(text, request=request)
    middle = RuntimeError(text)  # httpcore.ConnectError
    middle.__cause__ = ssl.SSLCertVerificationError(1, text)
    error.__cause__ = middle
    mapped = aws._transport_error(error, str(request.url), proxy)
    assert (type(mapped), str(mapped)) == (aws.SSLError, f"SSL validation failed for {request.url} {text}")


@pytest.mark.parametrize("error_class", [httpx.ConnectError, httpx.ConnectTimeout])
def test_a_proxy_that_cannot_be_reached_is_a_proxy_error(error_class):
    # urllib3 wraps any failure before the proxy answered as ProxyError (connectionpool.py
    # _wrap_proxy_error), which botocore raises as ProxyConnectionError; httpx raises ProxyError
    # only for a refused CONNECT.
    request = httpx.Request("GET", "http://s3:8000/b")
    mapped = aws._transport_error(error_class("refused", request=request), str(request.url), "http://127.0.0.1:1")
    assert (type(mapped), str(mapped)) == (aws.ProxyConnectionError,
                                           'Failed to connect to proxy URL: "http://127.0.0.1:1"')
    direct = aws._transport_error(error_class("refused", request=request), str(request.url), None)
    assert type(direct) in (aws.EndpointConnectionError, aws.ConnectTimeoutError)


# --------------------------------------------------------------------------------------------
# Adaptive mode: the rate limiter on a fake clock
# --------------------------------------------------------------------------------------------

ADAPTIVE_EVENTS = (
    [(0.1, False)] * 5 + [(0.05, True)] * 4 + [(0.3, False)] * 6 + [(0.01, True)] * 3
    + [(1.0, False)] * 10 + [(0.2, True), (0.2, False)] * 5 + [(2.5, False)] * 4
)


def _botocore_limiter_steps():
    """botocore's ClientRateLimiter on a fake clock, per event: (wait, enabled, rate, measured,
    capacity). A wait moves the clock, as the blocking acquire would."""
    from botocore.retries import adaptive, bucket, throttling

    now = [1000.0]

    class Clock:
        def current_time(self):
            return now[0]

    class Detector:
        flag = False

        def is_throttling_error(self, **_):
            return self.flag

    clock, detector = Clock(), Detector()
    token_bucket = bucket.TokenBucket(max_rate=1, clock=clock)
    limiter = adaptive.ClientRateLimiter(throttling.CubicCalculator(0, clock.current_time()),
                                         adaptive.RateClocker(clock), token_bucket, detector, clock)
    steps = []
    for dt, throttled in ADAPTIVE_EVENTS:
        now[0] += dt
        wait = 0.0
        if limiter._enabled:
            try:
                token_bucket.acquire(block=False)
            except bucket.CapacityNotAvailableError:
                wait = token_bucket._sleep_amount(1)
        if wait:
            now[0] += wait
            token_bucket._refill()
            token_bucket._current_capacity = max(token_bucket._current_capacity - 1, 0.0)
        detector.flag = throttled
        limiter.on_receiving_response()
        steps.append((round(wait, 6), limiter._enabled, round(token_bucket.max_rate, 9),
                      round(limiter._rate_clocker.measured_rate, 9), round(token_bucket.available_capacity, 9)))
    return steps


def test_adaptive_rate_limiter_matches_botocore(monkeypatch):
    theirs = BOTOCORE.value(_botocore_limiter_steps)
    now = [1000.0]

    async def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(aws, "_clock", lambda: now[0])
    monkeypatch.setattr(aws, "_sleep", advance)
    ours = aws._RateLimiter()
    for step, ((dt, throttled), their) in enumerate(zip(ADAPTIVE_EVENTS, theirs, strict=True)):
        now[0] += dt
        start = now[0]
        asyncio.run(ours.acquire())  # ours moves the fake clock while it waits
        assert round(now[0] - start, 6) == their[0], step
        ours.on_response(throttled)
        assert (ours.enabled, round(ours.fill_rate, 9), round(ours.measured_rate, 9),
                round(ours._capacity, 9)) == tuple(their[1:]), step


def test_adaptive_mode_retries_as_standard(aws_env):
    """Adaptive mode is standard mode plus the limiter: the same requests and errors."""
    (service, region, op, params, call), answers = CASES["ses-throttled-out"]
    def theirs_run():
        from botocore.config import Config

        return run_botocore(service, region, op, params, answers, Config(retries={"mode": "adaptive"}))

    theirs = BOTOCORE.value(theirs_run)
    ours = run_ours(service, region, call, answers, aws.RetryPolicy("adaptive"))
    assert (ours[0], ours[2]) == (theirs[0], theirs[2])
