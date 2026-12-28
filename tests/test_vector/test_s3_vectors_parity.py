# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""S3 Vectors requests, byte for byte against the boto3 calls the provider used to make,
with frozen time and fixed keys; the same results, errors and
parameter-check texts for the same answers. Only what the HTTP library adds may differ.

botocore's side is frozen in tests/aws_fixtures/vector.json.gz (tests/aws_frozen.py says how to
record it again); replaying it needs no botocore.
"""
import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from kirak.core import aws
from kirak.vector.providers.s3_vectors import S3VectorsStoreProvider
from tests.aws_fake import mock_client
from tests.aws_frozen import Frozen

BOTOCORE = Frozen("vector")

FROZEN = datetime(2026, 12, 4, 10, 0, 0)
ACCESS, SECRET = "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
REGION, BUCKET = "us-east-1", "kb-vectors"
TRANSPORT = {"accept", "accept-encoding", "connection", "content-length", "host", "user-agent",
             "amz-sdk-invocation-id"}
ARN = f"arn:aws:s3vectors:{REGION}:123456789012:bucket/{BUCKET}/index/docs"
INDEX = {"index": {"vectorBucketName": BUCKET, "indexName": "docs", "indexArn": ARN, "creationTime": 1.7e9,
                   "dataType": "float32", "dimension": 3, "distanceMetric": "cosine"}}
OK = (200, {"Content-Type": "application/json"}, "{}")


def _json(body, status=200):
    return (status, {"Content-Type": "application/json"}, json.dumps(body))


def _error(code, message, status):
    return (status, {"Content-Type": "application/json", "x-amzn-ErrorType": f"{code}:http://internal/"},
            json.dumps({"message": message}))


class _Raw:
    def __init__(self, body):
        self.body = body

    def stream(self, **_):
        yield self.body


def _strip(method, url, headers, body):
    headers = {k.lower(): (v.decode() if isinstance(v, bytes) else v) for k, v in headers.items()}
    body = body.encode() if isinstance(body, str) else bytes(body or b"")
    return method, url, {k: v for k, v in headers.items() if k not in TRANSPORT}, body


def _botocore(call, answers, max_retries=3):
    """botocore's side, as recorded (tests/aws_frozen.py)."""
    return BOTOCORE.value(lambda: _botocore_live(call, answers, max_retries))


def _botocore_live(call, answers, max_retries=3):
    import boto3
    from botocore.awsrequest import AWSResponse
    from botocore.config import Config
    sent, queue = [], list(answers)

    def before_send(request, **_):
        sent.append(_strip(request.method, request.url, dict(request.headers), request.body))
        status, headers, text = queue.pop(0) if queue else OK
        return AWSResponse(request.url, status, headers, _Raw(text.encode()))

    with patch("botocore.auth.get_current_datetime", lambda *a, **k: FROZEN), \
            patch("botocore.signers.get_current_datetime", lambda *a, **k: FROZEN), \
            patch("botocore.endpoint.time.sleep", lambda _: None):
        client = boto3.client("s3vectors", region_name=REGION, aws_access_key_id=ACCESS,
                              aws_secret_access_key=SECRET,
                              config=Config(retries={"mode": "standard", "max_attempts": max_retries}))
        client.meta.events.register("before-send", before_send)
        try:
            result = call(client)
            result.pop("ResponseMetadata", None)
        except Exception as e:  # noqa: BLE001 - compared by text
            result = ("error", str(e))
    return sent, result


async def _ours(operation, request, problems, answers, max_retries=3):
    provider = S3VectorsStoreProvider({"name": "s3v", "bucket": BUCKET, "region": REGION, "access_key_id": ACCESS,
                                       "secret_access_key": SECRET, "max_retries": max_retries})
    mock = mock_client(provider._client, answers)

    async def no_sleep(_):
        return None

    with patch.object(aws, "_now", lambda: FROZEN.replace(tzinfo=timezone.utc)), patch.object(aws, "_sleep", no_sleep):
        try:
            result = await provider._call_aws(operation, request, *problems)
        except Exception as e:  # noqa: BLE001 - compared by text
            result = ("error", str(e))
    return [_strip(r.method, str(r.url), dict(r.headers), r.content) for r in mock.requests], result


def _same(ours, theirs):
    for o, t in zip(ours, theirs, strict=True):
        differ = {k: (o[2].get(k), t[2].get(k)) for k in set(o[2]) | set(t[2]) if o[2].get(k) != t[2].get(k)}
        assert (o[0], o[1], differ, o[3]) == (t[0], t[1], {}, t[3])


QUERY = {"vectorBucketName": BUCKET, "indexName": "docs", "topK": 2, "queryVector": {"float32": [1.0, 0.5, -0.25]},
         "filter": {"lang": {"$eq": "en"}, "n": {"$gt": 1.5}}, "returnMetadata": True, "returnDistance": True}
PUT = {"vectorBucketName": BUCKET, "indexName": "docs", "vectors": [
    {"key": "a", "data": {"float32": [0.1, 0.2, 0.3]}, "metadata": {"text": "café \"x\"", "n": 2, "ok": True}},
    {"key": "b", "data": {"float32": [1.0, 2.0, 3.0]}}]}
CASES = {
    "create-index": ("CreateIndex", {"vectorBucketName": BUCKET, "indexName": "docs", "dataType": "float32",
                                     "dimension": 3, "distanceMetric": "cosine",
                                     "metadataConfiguration": {"nonFilterableMetadataKeys": ["text"]}}, [],
                     [_json({"indexArn": ARN})]),
    "get-index": ("GetIndex", {"vectorBucketName": BUCKET, "indexName": "docs"}, [], [_json(INDEX)]),
    "list-indexes": ("ListIndexes", {"vectorBucketName": BUCKET, "maxResults": 500, "nextToken": "t/1+"}, [],
                     [_json({"indexes": [{"indexName": "docs"}], "nextToken": "t2"})]),
    "put-vectors": ("PutVectors", PUT, [], [OK]),
    "get-vectors": ("GetVectors", {"vectorBucketName": BUCKET, "indexName": "docs", "keys": ["a", "b"],
                                   "returnData": True, "returnMetadata": True},
                    [], [_json({"vectors": [{"key": "a", "data": {"float32": [0.1]}, "metadata": {"m": 1}}]})]),
    "delete-vectors": ("DeleteVectors", {"vectorBucketName": BUCKET, "indexName": "docs", "keys": ["a"]}, [], [OK]),
    "query": ("QueryVectors", QUERY, [], [_json({"distanceMetric": "cosine",
                                                "vectors": [{"key": "a", "distance": 0.25}]})]),
    "bucket": ("GetVectorBucket", {"vectorBucketName": BUCKET}, [], [_json({"vectorBucket": {
        "vectorBucketName": BUCKET, "vectorBucketArn": "arn", "creationTime": 1.7e9}})]),
    "not-found": ("GetIndex", {"vectorBucketName": BUCKET, "indexName": "nope"}, [],
                  [_error("NotFoundException", "The specified index could not be found", 404)]),
    "conflict": ("CreateIndex", {"vectorBucketName": BUCKET, "indexName": "docs", "dataType": "float32",
                                 "dimension": 3, "distanceMetric": "cosine"}, [],
                 [_error("ConflictException", "Index already exists", 409)]),
    "throttled-out": ("QueryVectors", QUERY, [], [_error("TooManyRequestsException", "Slow down", 429)] * 4),
    "server-error-then-ok": ("GetIndex", {"vectorBucketName": BUCKET, "indexName": "docs"}, [],
                             [_error("InternalServerException", "oops", 500), _json(INDEX)]),
    "unmodeled-429": ("GetIndex", {"vectorBucketName": BUCKET, "indexName": "docs"}, [],
                      [_error("SomethingNew", "busy", 429), _json(INDEX)]),
}


@pytest.mark.parametrize("name", sorted(CASES))
async def test_requests_match_botocore(name, aws_env):
    operation, request, problems, answers = CASES[name]
    method = "".join("_" + c.lower() if c.isupper() else c for c in operation).lstrip("_")
    theirs_sent, theirs = _botocore(lambda c: getattr(c, method)(**request), answers)
    ours_sent, ours = await _ours(operation, request, problems, answers)
    _same(ours_sent, theirs_sent)
    if isinstance(theirs, dict):
        assert ours == json.loads(answers[-1][2])  # the same answer; boto3 turns creationTime into a datetime
    else:
        assert ours == theirs


async def test_no_retries(aws_env):
    answers = [_error("InternalServerException", "oops", 500)] * 2
    request = {"vectorBucketName": BUCKET, "indexName": "docs"}
    theirs_sent, theirs = _botocore(lambda c: c.get_index(**request), answers, max_retries=0)
    ours_sent, ours = await _ours("GetIndex", request, [], answers, max_retries=0)
    _same(ours_sent, theirs_sent)
    assert ours == theirs and len(ours_sent) == 1


BAD = {  # boto3's call, and the provider call that made it
    "short-index": ("get_index", {"vectorBucketName": BUCKET, "indexName": "ab"}, lambda p: p.describe_index("ab")),
    "dimension": ("create_index", {"vectorBucketName": BUCKET, "indexName": "docs", "dataType": "float32",
                                   "dimension": 0, "distanceMetric": "cosine"}, lambda p: p.create_index("docs", 0)),
    "dimension-type": ("create_index", {"vectorBucketName": BUCKET, "indexName": "dd", "dataType": "float32",
                                        "dimension": "3", "distanceMetric": "cosine"},
                       lambda p: p.create_index("dd", "3")),
    "top-k": ("query_vectors", {**QUERY, "topK": 0, "queryVector": {"float32": [1.0]}, "filter": None},
              lambda p: p.query("docs", [1.0], top_k=0)),
    "empty-key": ("delete_vectors", {"vectorBucketName": BUCKET, "indexName": "docs", "keys": ["a", ""]},
                  lambda p: p.delete("docs", ids=["a", ""])),
    "key-type": ("get_vectors", {"vectorBucketName": BUCKET, "indexName": "docs", "keys": [7], "returnData": True,
                                 "returnMetadata": True}, lambda p: p.fetch("docs", [7])),
    "vector-key": ("put_vectors", {"vectorBucketName": BUCKET, "indexName": "docs",
                                   "vectors": [{"key": "", "data": {"float32": [1.0]}}]},
                   lambda p: p.upsert("docs", [{"id": "", "values": [1]}])),
}


@pytest.mark.parametrize("name", sorted(BAD))
async def test_parameter_checks_match_botocore(name, aws_env):
    method, request, call = BAD[name]
    request = {k: v for k, v in request.items() if v is not None}
    theirs_sent, theirs = _botocore(lambda c: getattr(c, method)(**request), [])
    provider = S3VectorsStoreProvider({"name": "s3v", "bucket": BUCKET, "region": REGION, "access_key_id": ACCESS,
                                       "secret_access_key": SECRET})
    mock = mock_client(provider._client)
    with pytest.raises(aws.ParamValidationError) as ei:
        await call(provider)
    assert (mock.requests, theirs_sent) == ([], [])
    assert ("error", str(ei.value)) == theirs


async def test_short_bucket_and_index_match_botocore(aws_env):
    _, theirs = _botocore(lambda c: c.get_index(vectorBucketName="kb", indexName=""), [])
    provider = S3VectorsStoreProvider({"name": "s3v", "bucket": "kb", "region": REGION, "access_key_id": ACCESS,
                                       "secret_access_key": SECRET})
    with pytest.raises(aws.ParamValidationError) as ei:
        await provider.describe_index("")
    assert ("error", str(ei.value)) == theirs
