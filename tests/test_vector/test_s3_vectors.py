# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Amazon S3 Vectors store provider. tests.aws_fake.JsonStub checks every request's
operation and parameters, as botocore's Stubber did (test_s3_vectors_contract.py pins the
whole requests).
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from kirak.core import aws
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import VectorManifest
from kirak.core.providers import assert_provider_conforms
from kirak.vector import Vector
from kirak.vector.providers import VectorStoreProvider
from kirak.vector.providers.s3_vectors import S3VectorsStoreProvider
from tests.aws_fake import ANY
from tests.aws_fake import JsonStub as Stubber

SYSTEM = {"role": "system", "user_id": None}
USER = {"role": "user", "user_id": "42"}
BUCKET = "kb-vectors"
NOW = datetime(2026, 9, 23, tzinfo=timezone.utc)
ARN = "arn:aws:s3vectors:us-east-1:123456789012:bucket/kb-vectors/index/docs"


def _provider(**config):
    return S3VectorsStoreProvider({
        "name": "s3v", "bucket": BUCKET, "region": "us-east-1",
        "access_key_id": "AKIDTEST", "secret_access_key": "secret", **config,
    })


@pytest.fixture
def stubbed():
    provider = _provider()
    with Stubber(provider._client) as stub:
        yield provider, stub
        stub.assert_no_pending_responses()


def _index(name="docs", dims=3, metric="cosine"):
    return {"index": {"vectorBucketName": BUCKET, "indexName": name, "indexArn": ARN, "creationTime": NOW.timestamp(),
                      "dataType": "float32", "dimension": dims, "distanceMetric": metric}}


def _get_index(stub, name="docs", dims=3, metric="cosine"):
    stub.add_response("get_index", _index(name, dims, metric), {"vectorBucketName": BUCKET, "indexName": name})


async def _no_sleep(_):
    return None


@pytest.fixture(autouse=True)
def _isolated(aws_env):
    pass


async def _no_sleep(_):
    return None


@pytest.fixture(autouse=True)
def _isolated(aws_env):
    pass


class TestConfig:
    def test_conforms(self):
        assert_provider_conforms(S3VectorsStoreProvider, VectorStoreProvider)

    @pytest.mark.parametrize("missing", ["bucket", "region"])
    def test_bucket_and_region_required(self, missing):
        with pytest.raises(ConfigurationError, match=f"missing: {missing}"):
            _provider(**{missing: ""})

    def test_credentials_are_optional(self):
        provider = S3VectorsStoreProvider({"name": "s3v", "bucket": BUCKET, "region": "us-east-1"})
        assert provider._client.region == "us-east-1"

    def test_retries_configured(self):
        # 5 retries = 6 attempts in total.
        assert _provider(max_retries=5)._client.retry == aws.RetryPolicy(aws.STANDARD, 6)


class TestIndexes:
    async def test_create_index(self, stubbed):
        provider, stub = stubbed
        stub.add_response("create_index", {"indexArn": ARN}, {
            "vectorBucketName": BUCKET, "indexName": "docs", "dataType": "float32",
            "dimension": 1024, "distanceMetric": "euclidean",
        })
        _get_index(stub, dims=1024, metric="euclidean")
        assert await provider.create_index("docs", 1024, "euclidean") == {
            "name": "docs", "dimensions": 1024, "metric": "euclidean", "ready": True, "arn": ARN}

    async def test_create_index_marks_non_filterable_keys(self):
        provider = _provider(non_filterable_metadata_keys=["text"])
        with Stubber(provider._client) as stub:
            stub.add_response("create_index", {"indexArn": ARN}, {
                "vectorBucketName": BUCKET, "indexName": "docs", "dataType": "float32", "dimension": 3,
                "distanceMetric": "cosine", "metadataConfiguration": {"nonFilterableMetadataKeys": ["text"]},
            })
            _get_index(stub)
            await provider.create_index("docs", 3)

    async def test_dotproduct_rejected(self, stubbed):
        provider, _ = stubbed
        with pytest.raises(KirakException) as exc_info:
            await provider.create_index("docs", 3, "dotproduct")
        assert (exc_info.value.code, exc_info.value.details["field"]) == ("INVALID_PARAMS", "metric")

    async def test_existing_index_is_409(self, stubbed):
        provider, stub = stubbed
        stub.add_client_error("create_index", "ConflictException", "Index already exists", 409)
        with pytest.raises(KirakException) as exc_info:
            await provider.create_index("docs", 3)
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_INDEX_EXISTS", 409)

    async def test_list_indexes_pages_and_describes_each(self, stubbed):
        provider, stub = stubbed
        summary = {"vectorBucketName": BUCKET, "indexArn": ARN, "creationTime": NOW.timestamp()}
        stub.add_response("list_indexes", {"indexes": [dict(summary, indexName="aaa")], "nextToken": "t1"},
                          {"vectorBucketName": BUCKET, "maxResults": 500})
        stub.add_response("list_indexes", {"indexes": [dict(summary, indexName="bbb")]},
                          {"vectorBucketName": BUCKET, "maxResults": 500, "nextToken": "t1"})
        _get_index(stub, "aaa", 3)
        _get_index(stub, "bbb", 8, "euclidean")
        assert [(i["name"], i["dimensions"], i["metric"]) for i in await provider.list_indexes()] == [
            ("aaa", 3, "cosine"), ("bbb", 8, "euclidean")]

    async def test_delete_index(self, stubbed):
        provider, stub = stubbed
        stub.add_response("delete_index", {}, {"vectorBucketName": BUCKET, "indexName": "docs"})
        assert await provider.delete_index("docs") is None

    async def test_missing_index_is_404(self, stubbed):
        provider, stub = stubbed
        stub.add_client_error("get_index", "NotFoundException", "The specified index could not be found", 404)
        with pytest.raises(KirakException) as exc_info:
            await provider.describe_index("nope")
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_INDEX_NOT_FOUND", 404)
        assert exc_info.value.details == {"index": "nope", "bucket": BUCKET}


class TestVectors:
    async def test_upsert_batches_of_500(self, stubbed):
        provider, stub = stubbed
        vectors = [{"id": str(i), "values": [i, 0, 0], "metadata": {"n": i} if i == 0 else None} for i in range(501)]
        first = [{"key": "0", "data": {"float32": [0.0, 0.0, 0.0]}, "metadata": {"n": 0}}]
        first += [{"key": str(i), "data": {"float32": [float(i), 0.0, 0.0]}} for i in range(1, 500)]
        stub.add_response("put_vectors", {}, {"vectorBucketName": BUCKET, "indexName": "docs", "vectors": first})
        stub.add_response("put_vectors", {}, {"vectorBucketName": BUCKET, "indexName": "docs",
                                              "vectors": [{"key": "500", "data": {"float32": [500.0, 0.0, 0.0]}}]})
        assert await provider.upsert("docs", vectors) == {"upserted": 501}

    async def test_fetch_batches_of_100_in_request_order(self, stubbed):
        provider, stub = stubbed
        ids = [str(i) for i in range(101)]
        stub.add_response("get_vectors", {"vectors": [
            {"key": "1", "data": {"float32": [1.0]}, "metadata": {"a": 1}}, {"key": "0", "data": {"float32": [0.0]}},
        ]}, {"vectorBucketName": BUCKET, "indexName": "docs", "keys": ids[:100], "returnData": True,
             "returnMetadata": True})
        stub.add_response("get_vectors", {"vectors": []}, {"vectorBucketName": BUCKET, "indexName": "docs",
                                                           "keys": ["100"], "returnData": True, "returnMetadata": True})
        assert await provider.fetch("docs", ids) == [
            {"id": "0", "values": [0.0], "metadata": None}, {"id": "1", "values": [1.0], "metadata": {"a": 1}}]

    async def test_delete_by_ids(self, stubbed):
        provider, stub = stubbed
        stub.add_response("delete_vectors", {}, {"vectorBucketName": BUCKET, "indexName": "docs", "keys": ["a", "b"]})
        assert await provider.delete("docs", ids=["a", "b"]) == {"deleted": 2}

    async def test_delete_by_filter_rejected(self, stubbed):
        provider, _ = stubbed
        with pytest.raises(KirakException) as exc_info:
            await provider.delete("docs", filter={"k": 1})
        assert (exc_info.value.code, exc_info.value.details["field"]) == ("INVALID_PARAMS", "filter")

    @pytest.mark.parametrize("call", [
        lambda p: p.upsert("docs", [{"id": "a", "values": [1]}], namespace="t1"),
        lambda p: p.fetch("docs", ["a"], namespace="t1"),
        lambda p: p.query("docs", [1.0], namespace="t1"),
        lambda p: p.delete("docs", ids=["a"], namespace="t1"),
    ])
    async def test_namespaces_rejected(self, stubbed, call):
        provider, _ = stubbed
        with pytest.raises(KirakException) as exc_info:
            await call(provider)
        assert exc_info.value.details["field"] == "namespace"

    async def test_query_cosine_score_is_similarity(self, stubbed):
        provider, stub = stubbed
        stub.add_response("query_vectors", {"distanceMetric": "cosine", "vectors": [
            {"key": "a", "distance": 0.25, "metadata": {"lang": "en"}}, {"key": "b", "distance": 0.5},
        ]}, {"vectorBucketName": BUCKET, "indexName": "docs", "topK": 2, "queryVector": {"float32": [1.0, 0.0, 0.0]},
             "filter": {"lang": {"$eq": "en"}}, "returnMetadata": True, "returnDistance": True})
        matches = await provider.query("docs", [1, 0, 0], top_k=2, filter={"lang": {"$eq": "en"}})
        assert matches == [
            {"id": "a", "score": 0.75, "distance": 0.25, "metadata": {"lang": "en"}},
            {"id": "b", "score": 0.5, "distance": 0.5, "metadata": None},
        ]

    async def test_query_euclidean_score_is_distance(self, stubbed):
        provider, stub = stubbed
        stub.add_response("query_vectors", {"distanceMetric": "euclidean", "vectors": [{"key": "a", "distance": 2.0}]},
                          {"vectorBucketName": BUCKET, "indexName": "docs", "topK": 10, "queryVector": ANY,
                           "returnMetadata": True, "returnDistance": True})
        assert (await provider.query("docs", [1.0]))[0]["score"] == 2.0


class TestErrors:
    async def test_validation_error_is_400(self, stubbed):
        provider, stub = stubbed
        stub.add_client_error("put_vectors", "ValidationException", "Invalid vector dimension", 400)
        with pytest.raises(KirakException) as exc_info:
            await provider.upsert("docs", [{"id": "a", "values": [1.0]}])
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_STORE_ERROR", 400)
        assert "Invalid vector dimension" in exc_info.value.details["reason"]

    async def test_throttling_is_unavailable(self, stubbed):
        provider, stub = stubbed
        stub.add_client_error("query_vectors", "TooManyRequestsException", "Slow down", 429)
        with pytest.raises(KirakException) as exc_info:
            await provider.query("docs", [1.0])
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_STORE_ERROR", 502)
        assert exc_info.value.details == {"kind": "unavailable", "reason": "Slow down",
                                          "provider_code": "TooManyRequestsException"}

    async def test_unreachable_region_names_the_region(self, monkeypatch):
        provider = _provider(region="ap-south-1")

        def unreachable(request):
            raise httpx.ConnectError("Name or service not known", request=request)

        monkeypatch.setattr(aws, "_sleep", _no_sleep)
        provider._client._transport = httpx.MockTransport(unreachable)
        with pytest.raises(KirakException) as exc_info:
            await provider.describe_index("docs")
        assert (exc_info.value.code, exc_info.value.status_code) == ("VECTOR_STORE_ERROR", 502)
        reason = exc_info.value.details["reason"]
        assert "ap-south-1" in reason and "limited set of regions" in reason


class TestThroughTheModule:
    async def test_upsert_and_search_with_dimension_check(self, monkeypatch):
        monkeypatch.setenv("KIRAK_VECTOR_STORE_S3V_ACCESS_KEY_ID", "AKIDENV")
        monkeypatch.setenv("KIRAK_VECTOR_STORE_S3V_SECRET_ACCESS_KEY", "env-secret")
        manifest = VectorManifest(store={"default_provider": "s3v", "providers": {
            "s3v": {"type": "s3_vectors", "bucket": BUCKET, "region": "us-east-1"}}})
        module = Vector(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(vector=manifest)))
        for provider_set in module.provider_sets():
            provider_set.validate()
        provider = module._get_store_provider()
        assert (await provider._client._credentials()).access_key == "AKIDENV"

        with Stubber(provider._client) as stub:
            _get_index(stub)  # dimension check; cached afterwards
            stub.add_response("put_vectors", {}, {"vectorBucketName": BUCKET, "indexName": "docs", "vectors": ANY})
            stub.add_response("query_vectors", {"distanceMetric": "cosine", "vectors": [{"key": "a", "distance": 0.0}]},
                              {"vectorBucketName": BUCKET, "indexName": "docs", "topK": 1, "queryVector": ANY,
                               "returnMetadata": True, "returnDistance": True})
            await module.upsert({"index": "docs", "vectors": [{"id": "a", "values": [1, 0, 0]}]}, current_user=SYSTEM)
            result = await module.search({"index": "docs", "vector": [1, 0, 0], "top_k": 1}, current_user=USER)
            assert result["data"]["matches"][0]["score"] == 1.0

            with pytest.raises(KirakException) as exc_info:
                await module.search({"index": "docs", "vector": [1, 0]}, current_user=USER)
            assert exc_info.value.code == "VECTOR_DIMENSION_MISMATCH"
