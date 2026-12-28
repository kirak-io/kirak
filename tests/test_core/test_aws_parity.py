# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Parity of kirak.core.aws with botocore 1.44.18 (hosts,
signatures, presigned URLs, aws-chunked bodies). botocore built and signed each request with frozen
time and fixed keys, a before-send handler captured it, and ours must give the same.

botocore's side is frozen in tests/aws_fixtures/signing.json.gz (tests/aws_frozen.py says how to
record it again); replaying it needs no botocore.
"""
import hashlib
import io
import itertools
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from kirak.core import aws
from tests.aws_frozen import RECORD, Frozen

BOTOCORE = Frozen("signing")
FROZEN = datetime(2026, 12, 4, 10, 0, 0)
KEYS = aws.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
TOKEN = "FQoGZXIvYXdzEXAMPLE/SESSION+TOKEN="


class Captured(Exception):
    def __init__(self, request):
        self.request = request


def _capture(request, **_):
    raise Captured(request)


@pytest.fixture(autouse=True)
def _frozen_and_isolated(aws_env):
    if not RECORD:
        yield
        return
    from unittest.mock import patch

    with patch("botocore.auth.get_current_datetime", lambda *a, **k: FROZEN), \
            patch("botocore.signers.get_current_datetime", lambda *a, **k: FROZEN):
        yield


def _client(service, region, config: aws.EndpointConfig = aws.EndpointConfig(), token=None):
    import boto3
    from botocore.config import Config

    s3 = {"addressing_style": config.addressing_style, "use_accelerate_endpoint": config.use_accelerate,
          "us_east_1_regional_endpoint": "regional" if config.us_east_1_regional else "legacy",
          "use_arn_region": config.use_arn_region,
          "disable_s3_express_session_auth": config.s3_disable_express_session_auth,
          "s3_disable_multiregion_access_points": config.s3_disable_multiregion_access_points}
    kwargs = {"config": Config(signature_version="s3v4", s3=s3, use_fips_endpoint=config.use_fips,
                               use_dualstack_endpoint=config.use_dualstack)} if service == "s3" else {
        "config": Config(use_fips_endpoint=config.use_fips, use_dualstack_endpoint=config.use_dualstack)}
    client = boto3.client(service, region_name=region, endpoint_url=config.endpoint_url,
                          aws_access_key_id=KEYS.access_key, aws_secret_access_key=KEYS.secret_key,
                          aws_session_token=token, **kwargs)
    client.meta.events.register("before-send", _capture)
    return client


def _call(client, op, hash_body=False, **params):
    """The request botocore sent, as plain data: method, url, headers, body (or its SHA-256)."""
    try:
        getattr(client, op)(**params)
    except Captured as c:
        request = c.request
        body = _body(request)
        return {"method": request.method, "url": request.url, "headers": _headers(request),
                "body": hashlib.sha256(body).hexdigest() if hash_body else body}
    raise AssertionError("the request was not captured")


def _outcome(fn):
    """(url, signing region) or (error class name, text)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - both sides' errors are compared by name and text
        return (type(e).__name__, str(e))


def _scope_region(credential: str) -> str:
    return credential.split("/")[2]


# --------------------------------------------------------------------------------------------
# Hosts
# --------------------------------------------------------------------------------------------

REGIONS = ["us-east-1", "eu-west-2", "cn-north-1", "us-gov-west-1", "eusc-de-east-1", "us-iso-east-1",
           "ap-southeast-7", "mx-central-1", "auto", "aws-global"]
BUCKETS = ["kirak-bucket", "my.dotted.bucket", "Assets", "ab", "192.168.1.1", "my_bucket", "a" * 63,
           "arn:aws:s3:us-east-1:123456789012:accesspoint/myap",
           "arn:aws:s3:eu-west-2:123456789012:accesspoint/myap",
           "arn:aws-cn:s3:cn-north-1:123456789012:accesspoint/myap",
           "arn:aws:s3:us-east-1:123456789012:accesspoint/my_ap",
           "arn:aws:s3:us-east-1:123456789012:accesspoint/myap/extra",
           "arn:aws:s3:us-east-1:123456789012:bucket_name/x",
           "arn:aws:sqs:us-east-1:123456789012:accesspoint/myap",
           "arn:aws:s3:us-east-1:123456789012:accesspoint",
           # S3 Express One Zone: directory buckets (zone IDs of each length) and their access points
           "mybucket--use1-az4--x-s3", "mybucket--usw2-az12--x-s3", "mybucket--us-east-1a--x-s3",
           "mybucket--use1-lz1-a--x-s3", "mybucket--apne1-dfw-lz2-x--x-s3", "bad--x-s3", "My--use1-az4--x-s3",
           "myap--use1-az4--xa-s3", "myap--usw2-az12--xa-s3",
           # Outposts: bucket aliases and access point ARNs
           "test-accessp-o0b1d075431d83bebd--op-s3",
           "test-accessp-e0000075431d83bebd--op-s3",
           "test-accessp-x0000075431d83bebd--op-s3",
           "arn:aws:s3-outposts:us-west-2:123456789012:outpost/op-01234567890123456/accesspoint/reports",
           "arn:aws:s3-outposts:us-east-1:123456789012:outpost:op-01234567890123456:accesspoint:reports",
           "arn:aws:s3-outposts:cn-north-1:123456789012:outpost/op-01234567890123456/accesspoint/reports",
           # Object Lambda access points
           "arn:aws:s3-object-lambda:us-east-1:123456789012:accesspoint/mybanner",
           "arn:aws:s3-object-lambda:eu-west-2:123456789012:accesspoint:mybanner",
           "arn:aws:s3-object-lambda:us-east-1:123456789012:accesspoint/my.banner",
           # Multi-region access points
           "arn:aws:s3::123456789012:accesspoint/mfzwi23gnjvgw.mrap",
           "arn:aws-cn:s3::123456789012:accesspoint/mfzwi23gnjvgw.mrap"]
CONFIGS = {
    "default": aws.EndpointConfig(),
    "fips": aws.EndpointConfig(use_fips=True),
    "dualstack": aws.EndpointConfig(use_dualstack=True),
    "fips+dualstack": aws.EndpointConfig(use_fips=True, use_dualstack=True),
    "accelerate": aws.EndpointConfig(use_accelerate=True),
    "accelerate+dualstack": aws.EndpointConfig(use_accelerate=True, use_dualstack=True),
    "accelerate+fips": aws.EndpointConfig(use_accelerate=True, use_fips=True),
    "path": aws.EndpointConfig(addressing_style="path"),
    "virtual": aws.EndpointConfig(addressing_style="virtual"),
    "regional": aws.EndpointConfig(us_east_1_regional=True),
    "no-arn-region": aws.EndpointConfig(use_arn_region=False),
    "endpoint": aws.EndpointConfig(endpoint_url="https://s3.example.com"),
    "endpoint-http": aws.EndpointConfig(endpoint_url="http://minio.local:9000"),
    "endpoint-ip": aws.EndpointConfig(endpoint_url="http://127.0.0.1:9000"),
    "endpoint-ipv6": aws.EndpointConfig(endpoint_url="http://[::1]:9000"),
    "endpoint-path": aws.EndpointConfig(endpoint_url="https://gw.example.com/s3/"),
    "endpoint-virtual": aws.EndpointConfig(endpoint_url="https://s3.wasabisys.com", addressing_style="virtual"),
    "endpoint-http-virtual": aws.EndpointConfig(endpoint_url="http://minio.local:9000", addressing_style="virtual"),
    "endpoint-fips": aws.EndpointConfig(endpoint_url="https://s3.example.com", use_fips=True, use_dualstack=True),
    "endpoint-accelerate": aws.EndpointConfig(endpoint_url="https://s3.example.com", use_accelerate=True),
    "endpoint-r2": aws.EndpointConfig(endpoint_url="https://0123456789abcdef.r2.cloudflarestorage.com"),
    "no-express-session": aws.EndpointConfig(s3_disable_express_session_auth=True),
    "endpoint-no-express-session": aws.EndpointConfig(endpoint_url="https://s3.example.com",
                                                      s3_disable_express_session_auth=True),
    "no-mrap": aws.EndpointConfig(s3_disable_multiregion_access_points=True),
}


def _scope(credential: str):
    """(region, signing name) of a credential scope."""
    parts = credential.split("/")
    return parts[2], parts[3]


def _botocore_s3(client, bucket, presign):
    """The URL of object "k", the region and name signed for."""
    if presign:
        url = client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": "k"}, ExpiresIn=60)
        return (url.split("?", 1)[0], *_scope(parse_qs(urlsplit(url).query)["X-Amz-Credential"][0]))
    request = _call(client, "delete_object", Bucket=bucket, Key="k")
    return (request["url"], *_scope(request["headers"]["Authorization"]))


def _ours_s3(bucket, region, config, presign):
    endpoint = aws.s3_endpoint(bucket, region, config, presign=presign)
    return aws.join_url(endpoint.url, "/k"), endpoint.signing_region, endpoint.signing_name


@pytest.mark.parametrize("config_name", sorted(CONFIGS))
@pytest.mark.parametrize("region", REGIONS)
def test_s3_hosts(region, config_name):
    config = CONFIGS[config_name]
    forms = list(itertools.product(BUCKETS, (False, True)))

    def theirs():
        client = _outcome(lambda: _client("s3", region, config))
        if isinstance(client, tuple):
            return {"client": client}
        return {"outcomes": [_outcome(lambda b=b, p=p: _botocore_s3(client, b, p)) for b, p in forms]}

    botocore = BOTOCORE.value(theirs)
    if "client" in botocore:
        pytest.fail(f"botocore could not make the client: {botocore['client']}")
    differences = []
    for (bucket, presign), them in zip(forms, botocore["outcomes"], strict=True):
        ours = _outcome(lambda b=bucket, p=presign: _ours_s3(b, region, config, p))
        if ours != them:
            differences.append(f"{bucket} presign={presign}: botocore {them} / ours {ours}")
    assert not differences, "\n".join(differences)


@pytest.mark.parametrize("service,op,params", [
    ("ses", "get_send_quota", {}),
    ("sns", "get_sms_sandbox_account_status", {}),
    ("s3vectors", "get_vector_bucket", {"vectorBucketName": "kirak-vectors"}),
])
@pytest.mark.parametrize("config_name", ["default", "fips", "dualstack", "fips+dualstack", "endpoint", "endpoint-fips"])
@pytest.mark.parametrize("region", ["us-east-1", "eu-west-2", "cn-north-1", "us-gov-west-1", "us-gov-east-1",
                                    "eusc-de-east-1", "us-iso-east-1"])
def test_service_hosts(service, op, params, config_name, region):
    config = CONFIGS[config_name]

    def theirs():
        request = _call(_client(service, region, config), op, **params)
        url = request["url"] if service != "s3vectors" else request["url"].rsplit("/", 1)[0]
        return url.rstrip("/"), _scope_region(request["headers"]["Authorization"])

    def ours():
        endpoint = aws.service_endpoint(service, region, config)
        return endpoint.url.rstrip("/"), endpoint.signing_region

    assert _outcome(ours) == BOTOCORE.value(lambda: _outcome(theirs))


# --------------------------------------------------------------------------------------------
# Signatures, presigned URLs, bodies
# --------------------------------------------------------------------------------------------

RAW_EMAIL = ("From: Kirak <no-reply@example.com>\r\nTo: a+b@example.com\r\nSubject: =?utf-8?b?w6k=?=\r\n"
             "Content-Type: text/plain; charset=utf-8\r\n\r\nHello & bye, 100% = done\r\n").encode()
KEYS_TO_TRY = ["a.txt", "dir/a b+c%d~e.txt", "q?x#y[1].txt", "dir//double", "/leading", "café/ü.png",
               "k" * 1024, "*()!'$&,;=:@"]
# Fixed test ids for the long values: the frozen answers are found by test id, and pytest before 9.2
# puts the whole value in it.
KEY_PARAMS = [pytest.param(key, id="key6") if len(key) == 1024 else key for key in KEYS_TO_TRY]
OTHER_BUCKET_FORMS = ["mybucket--use1-az4--x-s3", "arn:aws:s3:us-east-1:123456789012:accesspoint/myap",
                      "arn:aws:s3-object-lambda:us-east-1:123456789012:accesspoint/mybanner",
                      "arn:aws:s3-outposts:us-east-1:123456789012:outpost/op-01234567890123456/accesspoint/r",
                      "arn:aws:s3::123456789012:accesspoint/mfzwi23gnjvgw.mrap",
                      "test-accessp-o0b1d075431d83bebd--op-s3"]
# What botocore adds while or after signing (Content-Length when the request is prepared): not
# inputs to the signer.
UNSIGNED_INPUT = {"authorization", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256", "user-agent",
                  "amz-sdk-invocation-id", "amz-sdk-request", "content-length"}


def _headers(request):
    return {k: (v.decode() if isinstance(v, bytes) else v) for k, v in request.headers.items()}


def _body(request) -> bytes:
    body = request.body
    if body is None:
        return b""
    if isinstance(body, str):
        return body.encode("utf-8")
    if hasattr(body, "read"):
        if hasattr(body, "seek"):
            body.seek(0)
        return body.read()
    return bytes(body)


def _sign_like(request, service, credentials, raw_body=None):
    """Sign botocore's request with ours, from what it had before signing."""
    headers = request["headers"]
    auth = headers["Authorization"]
    s3 = service == "s3"
    inputs = {k: v for k, v in headers.items() if k.lower() not in UNSIGNED_INPUT}
    payload = headers.get("X-Amz-Content-SHA256") if s3 else None
    body = raw_body if raw_body is not None else request["body"]
    ours = aws.sign(request["method"], request["url"], inputs, body, credentials=credentials,
                    region=_scope_region(auth), service=auth.split("/")[3], s3=s3, payload_hash=payload,
                    now=FROZEN.replace(tzinfo=timezone.utc))
    return ours["Authorization"], auth


def _cases():
    for region, token in (("us-east-1", None), ("eu-west-2", TOKEN), ("cn-north-1", None)):
        yield f"ses-send-{region}", "ses", region, token, "send_raw_email", {
            "RawMessage": {"Data": RAW_EMAIL}, "Source": "Kirak <no-reply@example.com>",
            "Destinations": ["a+b@example.com"]}
        yield f"ses-quota-{region}", "ses", region, token, "get_send_quota", {}
        yield f"sns-publish-{region}", "sns", region, token, "publish", {
            "PhoneNumber": "+447700900123", "Message": "Your code is 123 456 & it's valid / 5 min = ok é"}
        yield f"sns-sandbox-{region}", "sns", region, token, "get_sms_sandbox_account_status", {}
        yield f"vec-put-{region}", "s3vectors", region, token, "put_vectors", {
            "vectorBucketName": "kirak-vectors", "indexName": "docs-idx",
            "vectors": [{"key": "a", "data": {"float32": [0.1, 0.2]}, "metadata": {"t": "x é"}}]}
        yield f"vec-query-{region}", "s3vectors", region, token, "query_vectors", {
            "vectorBucketName": "kirak-vectors", "indexName": "docs-idx", "topK": 3,
            "queryVector": {"float32": [0.1, 0.2]}, "returnMetadata": True, "filter": {"t": {"$eq": "x"}}}
        for i, key in enumerate(KEYS_TO_TRY):
            yield f"s3-delete-{region}-{i}", "s3", region, token, "delete_object", {"Bucket": "kirak-bucket", "Key": key}
        for i, bucket in enumerate(OTHER_BUCKET_FORMS if aws.partition(region).name == "aws" else []):
            yield f"s3-form-{region}-{i}", "s3", region, token, "delete_object", {"Bucket": bucket, "Key": "a b.txt"}
        yield f"s3-list-{region}", "s3", region, token, "list_objects_v2", {
            "Bucket": "kirak-bucket", "Prefix": "uploads/a b+c", "MaxKeys": 1, "EncodingType": "url",
            "ContinuationToken": "1ueGcxLPRx1Tr/XYExHnhbYLgveDs2J/wm36Hy4vbOwM="}


@pytest.mark.parametrize("name,service,region,token,op,params", list(_cases()), ids=lambda v: v if isinstance(v, str) else None)
def test_signature(name, service, region, token, op, params):
    request = BOTOCORE.value(lambda: _call(_client(service, region, token=token), op, **params))
    ours, theirs = _sign_like(request, service, aws.Credentials(KEYS.access_key, KEYS.secret_key, token))
    assert ours == theirs


@pytest.mark.parametrize("scheme_endpoint", [None, "https://acct.r2.cloudflarestorage.com", "http://127.0.0.1:9000"])
@pytest.mark.parametrize("body", [b"", b"hello world", pytest.param(b"\x89PNG" + bytes(range(256)) * 5000, id="body2")])
@pytest.mark.parametrize("token", [None, TOKEN])
def test_put_object(scheme_endpoint, body, token):
    """https: aws-chunked with the trailer; http: the plain body with a CRC32 header."""
    def theirs():
        client = _client("s3", "auto" if scheme_endpoint and "r2" in scheme_endpoint else "eu-west-2",
                         aws.EndpointConfig(endpoint_url=scheme_endpoint), token)
        return _call(client, "put_object", hash_body=True, Bucket="kirak-bucket", Key="dir/a b.png", Body=body,
                     ContentType="image/png", ACL="public-read")

    request = BOTOCORE.value(theirs)
    headers = request["headers"]
    if (scheme_endpoint or "https").startswith("https"):
        assert request["body"] == hashlib.sha256(aws.aws_chunked(body)).hexdigest()
        assert headers["X-Amz-Content-SHA256"] == aws.STREAMING_UNSIGNED_PAYLOAD_TRAILER
        assert headers["X-Amz-Decoded-Content-Length"] == str(len(body))
    else:
        assert request["body"] == hashlib.sha256(body).hexdigest()
        assert headers["x-amz-checksum-crc32"] == aws.crc32_base64(body)
        assert headers["X-Amz-Content-SHA256"] == aws.sha256_hex(body)
    ours, theirs_auth = _sign_like(request, "s3", aws.Credentials(KEYS.access_key, KEYS.secret_key, token),
                                   raw_body=body)
    assert ours == theirs_auth


@pytest.mark.parametrize("key", KEY_PARAMS)
@pytest.mark.parametrize("region,config_name", [("us-east-1", "default"), ("eu-west-2", "default"),
                                                ("eu-west-2", "fips"), ("cn-north-1", "default"),
                                                ("auto", "endpoint-r2"), ("us-east-1", "endpoint-ip"),
                                                ("eu-west-2", "path"), ("us-east-1", "endpoint-path")])
@pytest.mark.parametrize("token", [None, TOKEN])
@pytest.mark.parametrize("bucket", ["kirak-bucket", "my.dotted.bucket", "mybucket--use1-az4--x-s3",
                                    "arn:aws:s3:eu-west-2:123456789012:accesspoint/myap",
                                    "arn:aws:s3-object-lambda:eu-west-2:123456789012:accesspoint/mybanner",
                                    "arn:aws:s3-outposts:eu-west-2:123456789012:outpost/op-01234567890123456/accesspoint/r",
                                    "arn:aws:s3::123456789012:accesspoint/mfzwi23gnjvgw.mrap"])
def test_presigned_url(key, region, config_name, token, bucket):
    """Byte-identical presigned URLs."""
    config = CONFIGS[config_name]
    theirs = BOTOCORE.value(lambda: _outcome(lambda: _client("s3", region, config, token).generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=900)))

    def ours():
        endpoint = aws.s3_endpoint(bucket, region, config, presign=True)
        url = aws.join_url(endpoint.url, "/" + aws.encode_key(key))
        return aws.presign_s3(url, credentials=aws.Credentials(KEYS.access_key, KEYS.secret_key, token),
                              region=endpoint.signing_region, service=endpoint.signing_name, expires=900,
                              now=FROZEN.replace(tzinfo=timezone.utc))

    assert _outcome(ours) == theirs


@pytest.mark.parametrize("key", KEY_PARAMS)
@pytest.mark.parametrize("config_name", ["default", "path", "endpoint-ip", "endpoint-path"])
def test_object_urls(key, config_name):
    """The URL of an object request, key encoding included."""
    config = CONFIGS[config_name]
    url = BOTOCORE.value(lambda: _call(_client("s3", "eu-west-2", config), "delete_object",
                                       Bucket="kirak-bucket", Key=key)["url"])
    endpoint = aws.s3_endpoint("kirak-bucket", "eu-west-2", config)
    assert aws.join_url(endpoint.url, "/" + aws.encode_key(key)) == url


def test_list_url_without_a_key():
    """A bucket-level request (the query is the operation's: list-type=2&encoding-type=url)."""
    for config_name in ("default", "path", "endpoint-path"):
        config = CONFIGS[config_name]
        url = BOTOCORE.value(lambda c=config: _call(_client("s3", "eu-west-2", c), "list_objects_v2",
                                                    Bucket="kirak-bucket")["url"])
        endpoint = aws.s3_endpoint("kirak-bucket", "eu-west-2", config)
        assert aws.join_url(endpoint.url, "") == url.split("?", 1)[0], config_name


def test_aws_chunked_is_botocores_wrapper():
    datas = (b"", b"a", b"x" * (aws.AWS_CHUNK_SIZE * 2 + 1))

    def theirs():
        from botocore.httpchecksum import AwsChunkedWrapper, Crc32Checksum

        return [hashlib.sha256(AwsChunkedWrapper(io.BytesIO(data), checksum_cls=Crc32Checksum,
                                                 checksum_name="x-amz-checksum-crc32").read()).hexdigest()
                for data in datas]

    assert [hashlib.sha256(aws.aws_chunked(data)).hexdigest() for data in datas] == BOTOCORE.value(theirs)

