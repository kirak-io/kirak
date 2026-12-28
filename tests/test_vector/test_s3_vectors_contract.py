# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The S3 Vectors contract: the requests AWS receives and the
results and errors an app sees, pinned on today's boto3 code so Kirak's own AWS client must give
the same. The provider talks to a local stand-in for AWS (tests/aws_fake.py) through
AWS_ENDPOINT_URL_S3VECTORS, which both implementations honour.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import KirakException
from kirak.vector.operations._common import call_provider
from kirak.vector.providers.s3_vectors import S3VectorsStoreProvider
from tests.aws_fake import (
    ACCESS_KEY,
    SECRET_KEY,
    closed_port_url,
    json_error,
)

BUCKET = "kirak-vectors"
REGION = "us-east-1"
INDEX = "docs-idx"
ARN = f"arn:aws:s3vectors:{REGION}:123456789012:bucket/{BUCKET}/index/{INDEX}"


def _store(fake, **config):
    fake.env.setenv("AWS_ENDPOINT_URL_S3VECTORS", fake.url)
    return S3VectorsStoreProvider({"name": "main", "bucket": BUCKET, "region": REGION,
                                   "access_key_id": ACCESS_KEY, "secret_access_key": SECRET_KEY, **config})


def _index(name=INDEX, dimension=3, metric="cosine"):
    return {"index": {"vectorBucketName": BUCKET, "indexName": name, "indexArn": ARN, "dataType": "float32",
                      "dimension": dimension, "distanceMetric": metric, "creationTime": 1764842400}}


def _error(fake, code, message, status):
    status, body, headers = json_error(code, message, status)
    fake.reply(status, body, headers)


def _check_request(r, operation):
    assert (r.method, r.path, r.signature_ok) == ("POST", f"/{operation}", True)
    assert (r.access_key, r.region, r.service) == (ACCESS_KEY, REGION, "s3vectors")
    assert r.headers["content-type"] == "application/json"


class TestIndexes:
    async def test_create_index(self, fake_aws):
        fake_aws.reply(200, {})
        fake_aws.reply(200, _index())
        result = await _store(fake_aws, non_filterable_metadata_keys=["text"]).create_index(INDEX, 3, "cosine")
        assert result == {"name": INDEX, "dimensions": 3, "metric": "cosine", "ready": True, "arn": ARN}
        create, get = fake_aws.received
        _check_request(create, "CreateIndex")
        assert create.body == (b'{"vectorBucketName": "kirak-vectors", "indexName": "docs-idx", "dataType": "float32", '
                               b'"dimension": 3, "distanceMetric": "cosine", '
                               b'"metadataConfiguration": {"nonFilterableMetadataKeys": ["text"]}}')
        _check_request(get, "GetIndex")
        assert get.json == {"vectorBucketName": BUCKET, "indexName": INDEX}

    async def test_list_indexes_pages_then_describes_each(self, fake_aws):
        fake_aws.reply(200, {"indexes": [{"indexName": "a-idx"}], "nextToken": "tok"})
        fake_aws.reply(200, {"indexes": [{"indexName": "b-idx"}]})
        fake_aws.reply(200, _index("a-idx", 3))
        fake_aws.reply(200, _index("b-idx", 8, "euclidean"))
        result = await _store(fake_aws).list_indexes()
        assert [(i["name"], i["dimensions"], i["metric"]) for i in result] == [("a-idx", 3, "cosine"), ("b-idx", 8, "euclidean")]
        first, second = fake_aws.received[:2]
        assert first.json == {"vectorBucketName": BUCKET, "maxResults": 500}
        assert second.json == {"vectorBucketName": BUCKET, "maxResults": 500, "nextToken": "tok"}

    async def test_delete_index(self, fake_aws):
        fake_aws.reply(200, {})
        await _store(fake_aws).delete_index(INDEX)
        _check_request(fake_aws.received[0], "DeleteIndex")


class TestVectors:
    async def test_upsert_in_batches_of_500(self, fake_aws):
        vectors = [{"id": f"v{i}", "values": [1, 0.5, 0.25], "metadata": {"n": i}} for i in range(501)]
        vectors[0]["metadata"] = None
        assert await _store(fake_aws).upsert(INDEX, vectors) == {"upserted": 501}
        first, second = fake_aws.received
        _check_request(first, "PutVectors")
        assert [len(r.json["vectors"]) for r in (first, second)] == [500, 1]
        assert first.json["vectors"][0] == {"key": "v0", "data": {"float32": [1.0, 0.5, 0.25]}}
        assert first.json["vectors"][1] == {"key": "v1", "data": {"float32": [1.0, 0.5, 0.25]}, "metadata": {"n": 1}}
        assert first.body.startswith(b'{"vectorBucketName": "kirak-vectors", "indexName": "docs-idx", "vectors": '
                                     b'[{"key": "v0", "data": {"float32": [1.0, 0.5, 0.25]}}')

    async def test_fetch_in_batches_of_100_keeps_the_order(self, fake_aws):
        ids = [f"v{i}" for i in range(101)]
        fake_aws.reply(200, {"vectors": [{"key": "v1", "data": {"float32": [0.5]}, "metadata": {"t": "x"}},
                                         {"key": "v0", "data": {"float32": [1.0]}}]})
        fake_aws.reply(200, {"vectors": []})
        result = await _store(fake_aws).fetch(INDEX, ids)
        assert result == [{"id": "v0", "values": [1.0], "metadata": None},
                          {"id": "v1", "values": [0.5], "metadata": {"t": "x"}}]
        first, second = fake_aws.received
        assert first.json == {"vectorBucketName": BUCKET, "indexName": INDEX, "keys": ids[:100],
                              "returnData": True, "returnMetadata": True}
        assert second.json["keys"] == ["v100"]

    async def test_delete_by_ids(self, fake_aws):
        fake_aws.reply(200, {})
        assert await _store(fake_aws).delete(INDEX, ids=["a", "b"]) == {"deleted": 2}
        assert fake_aws.received[0].json == {"vectorBucketName": BUCKET, "indexName": INDEX, "keys": ["a", "b"]}

    async def test_query(self, fake_aws):
        fake_aws.reply(200, {"distanceMetric": "cosine",
                             "vectors": [{"key": "a", "distance": 0.25, "metadata": {"t": "x"}}, {"key": "b", "distance": 0.5}]})
        result = await _store(fake_aws).query(INDEX, [1, 2, 3], top_k=2, filter={"t": {"$eq": "x"}})
        assert result == [{"id": "a", "score": 0.75, "distance": 0.25, "metadata": {"t": "x"}},
                          {"id": "b", "score": 0.5, "distance": 0.5, "metadata": None}]
        assert fake_aws.received[0].body == (
            b'{"vectorBucketName": "kirak-vectors", "indexName": "docs-idx", "topK": 2, '
            b'"queryVector": {"float32": [1.0, 2.0, 3.0]}, "returnMetadata": true, "returnDistance": true, '
            b'"filter": {"t": {"$eq": "x"}}}')


class TestErrors:
    async def test_a_missing_index(self, fake_aws):
        _error(fake_aws, "NotFoundException", "The specified index could not be found", 404)
        with pytest.raises(KirakException) as ei:
            await _store(fake_aws).describe_index(INDEX)
        assert (ei.value.code, ei.value.status_code, ei.value.message) == (
            "VECTOR_INDEX_NOT_FOUND", 404, "S3 Vectors: The specified index could not be found")
        assert ei.value.details == {"index": INDEX, "bucket": BUCKET}

    async def test_an_existing_index(self, fake_aws):
        _error(fake_aws, "ConflictException", "An index with that name already exists", 409)
        with pytest.raises(KirakException) as ei:
            await _store(fake_aws).create_index(INDEX, 3)
        assert (ei.value.code, ei.value.status_code, ei.value.details) == (
            "VECTOR_INDEX_EXISTS", 409, {"index": INDEX})

    @pytest.mark.parametrize("code,status,kind,http", [
        ("AccessDeniedException", 403, "unavailable", 502),
        ("ValidationException", 400, "rejected", 400),
    ])
    async def test_other_aws_errors(self, fake_aws, code, status, kind, http):
        _error(fake_aws, code, "message from AWS", status)
        with pytest.raises(KirakException) as ei:
            await _store(fake_aws).query(INDEX, [1.0])
        assert (ei.value.code, ei.value.status_code) == ("VECTOR_STORE_ERROR", http)
        assert ei.value.details == {"kind": kind, "reason": "message from AWS", "provider_code": code}

    async def test_an_error_code_in_the_body(self, fake_aws):
        fake_aws.reply(409, {"__type": "com.amazonaws.s3vectors#ConflictException", "message": "exists"})
        with pytest.raises(KirakException) as ei:
            await _store(fake_aws).create_index(INDEX, 3)
        assert ei.value.code == "VECTOR_INDEX_EXISTS"

    @pytest.mark.parametrize("config,attempts", [({}, 4), ({"max_retries": 0}, 1), ({"max_retries": 1}, 2)])
    async def test_max_retries_counts_retries_after_the_first_try(self, fake_aws, config, attempts):
        fake_aws.default(lambda _r: __import__("tests.aws_fake", fromlist=["Reply"]).Reply(
            500, b'{"message": "internal"}', {"x-amzn-ErrorType": "InternalServerException"}))
        with pytest.raises(KirakException) as ei:
            await _store(fake_aws, **config).describe_index(INDEX)
        assert len(fake_aws.received) == attempts
        # A 5xx is AWS's failure, whatever its code: unavailable (502), not the caller's request.
        assert (ei.value.code, ei.value.status_code) == ("VECTOR_STORE_ERROR", 502)
        assert ei.value.details == {"kind": "unavailable", "reason": "internal",
                                    "provider_code": "InternalServerException"}

    async def test_unreachable(self, aws_env):
        aws_env.setenv("AWS_ENDPOINT_URL_S3VECTORS", closed_port_url())
        store = S3VectorsStoreProvider({"name": "main", "bucket": BUCKET, "region": REGION, "max_retries": 0,
                                        "access_key_id": ACCESS_KEY, "secret_access_key": SECRET_KEY})
        with pytest.raises(KirakException) as ei:
            await store.describe_index(INDEX)
        assert (ei.value.code, ei.value.status_code) == ("VECTOR_STORE_ERROR", 502)
        assert ei.value.details == {"kind": "unavailable", "reason": (
            f"could not reach S3 Vectors in region '{REGION}'; it is available in a limited set of regions, "
            f"check the region in kirak.json")}

    @pytest.mark.parametrize("call", [
        lambda s: s.describe_index("ab"),        # index names are at least 3 characters
        lambda s: s.query(INDEX, [1.0], top_k=0),
        lambda s: s.create_index(INDEX, 0),
    ])
    async def test_invalid_parameters_are_refused_before_sending_and_are_unexpected(self, fake_aws, call):
        store = _store(fake_aws)
        with pytest.raises(Exception) as raw:
            await call(store)
        assert type(raw.value).__name__ == "ParamValidationError"
        assert str(raw.value).startswith("Parameter validation failed:\n")
        vector = SimpleNamespace(logger=MagicMock())
        with pytest.raises(KirakException) as ei:
            await call_provider(vector, "VECTOR_STORE_ERROR", call(store))
        assert (ei.value.status_code, ei.value.details) == (500, {"kind": "unexpected"})
        assert fake_aws.received == []

    async def test_no_credentials_is_unexpected(self, fake_aws):
        store = _store(fake_aws, access_key_id=None, secret_access_key=None)
        with pytest.raises(Exception) as raw:
            await store.describe_index(INDEX)
        assert (type(raw.value).__name__, str(raw.value)) == ("NoCredentialsError", "Unable to locate credentials")


class TestCheck:
    async def test_ok(self, fake_aws):
        fake_aws.reply(200, {"vectorBucket": {"vectorBucketName": BUCKET}})
        result = await _store(fake_aws).check()
        assert (result.status, result.message, result.detail) == (
            pc.OK, f"The vector bucket '{BUCKET}' is readable", {"bucket": BUCKET, "region": REGION})
        _check_request(fake_aws.received[0], "GetVectorBucket")
        assert fake_aws.received[0].json == {"vectorBucketName": BUCKET}

    async def test_missing_bucket(self, fake_aws):
        _error(fake_aws, "NotFoundException", "The specified vector bucket could not be found", 404)
        result = await _store(fake_aws).check()
        assert (result.code, result.message) == (
            pc.RESOURCE_NOT_FOUND,
            f"S3 Vectors in region '{REGION}': vector bucket '{BUCKET}' does not exist (NotFoundException)")

    async def test_refused_key(self, fake_aws):
        _error(fake_aws, "UnrecognizedClientException", "The security token included in the request is invalid", 403)
        result = await _store(fake_aws).check()
        assert (result.code, result.message) == (
            pc.CREDENTIALS_INVALID, f"S3 Vectors in region '{REGION}' rejected the credentials (UnrecognizedClientException)")
