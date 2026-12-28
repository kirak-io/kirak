# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Amazon S3 Vectors store over Kirak's own AWS client (REST-JSON, as boto3's "s3vectors" client).

One provider instance maps to one existing vector bucket; indexes live inside it. The
bucket is infrastructure, like the Storage module's S3 bucket: create it in AWS first.

S3 Vectors differs from the other stores in ways callers can see:
- metrics are "cosine" and "euclidean" only (no "dotproduct");
- there are no namespaces (use a metadata filter or a separate index);
- vectors can be deleted by id only, not by filter;
- a query returns a distance, not a score (see query()).
Region availability is limited; AWS rejects an unsupported region itself.
"""

from typing import Any, Dict, List, Optional

from kirak.catalog.specs import vector as _specs
from kirak.core import aws, aws_credentials
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNAVAILABLE, provider_error
from kirak.core.provider_check import CheckResult, aws_call, aws_error_kind, aws_http_status

from ._http import DEFAULT_MAX_RETRIES
from .base import VectorStoreProvider

STORE_ERROR = "VECTOR_STORE_ERROR"

METRICS = ("cosine", "euclidean")
DATA_TYPE = "float32"
# Largest batches the API accepts per call.
MAX_PUT = 500
MAX_GET = 100
MAX_DELETE = 500
LIST_PAGE_SIZE = 500
MIN_NAME_LENGTH = 3

# Modeled errors (botocore's s3vectors model): the retryable ones map to their throttling flag.
_RETRYABLE = {"ServiceUnavailableException": False, "TooManyRequestsException": True,
              "InternalServerException": False, "RequestTimeoutException": False}
_COMMON = dict.fromkeys(("ValidationException", "AccessDeniedException", "NotFoundException"))
_KMS = dict.fromkeys(("KmsInvalidKeyUsageException", "KmsInvalidStateException", "KmsNotFoundException",
                      "KmsDisabledException"))
_ERRORS = {**_COMMON, **_RETRYABLE}
_VECTOR_ERRORS = {**_ERRORS, **_KMS}
ERRORS = {
    "CreateIndex": {**_ERRORS, **dict.fromkeys(("ConflictException", "ServiceQuotaExceededException"))},
    "DeleteIndex": _ERRORS, "ListIndexes": _ERRORS, "GetIndex": _ERRORS, "GetVectorBucket": _ERRORS,
    "PutVectors": {**_VECTOR_ERRORS, "ServiceQuotaExceededException": None},
    "DeleteVectors": _VECTOR_ERRORS, "GetVectors": _VECTOR_ERRORS, "QueryVectors": _VECTOR_ERRORS,
}


class S3VectorsStoreProvider(VectorStoreProvider):
    """
    Config keys: bucket (required, an existing vector bucket name); region (required);
    access_key_id and secret_access_key are secrets read from env (both optional: without them
    the AWS default credential chain finds the keys); non_filterable_metadata_keys (metadata keys new
    indexes store without making filterable -- put long chunk text here, since filterable
    metadata is size-limited); max_retries (default 3, standard AWS retry mode).

    Requires: pip install kirak[vector-s3vectors]
    """

    TYPE_NAME = "s3_vectors"
    SECRET_FIELDS = _specs.S3_VECTORS.secret_fields

    def __init__(self, config: Dict[str, Any], vector: Any = None):
        super().__init__(config, vector)
        self._require("bucket", "region")
        if bool(self.config.get("access_key_id")) != bool(self.config.get("secret_access_key")):
            self._require("access_key_id", "secret_access_key")  # both or neither; AWS would refuse it less clearly
        self.bucket = self.config["bucket"]
        self.region = self.config["region"]
        max_retries = self._int_setting("max_retries", DEFAULT_MAX_RETRIES, minimum=0)
        self.non_filterable_keys = list(self.config.get("non_filterable_metadata_keys") or [])
        aws.check_region(self.region)  # InvalidRegionError, as boto3.client raised it
        if self.config.get("access_key_id"):
            credentials = aws_credentials.static_credentials(self.config["access_key_id"],
                                                             self.config["secret_access_key"])
        else:
            credentials = aws_credentials.credential_source(self.region)
        # boto3 had Config(retries={"mode": "standard", "max_attempts": max_retries}): retries only,
        # plus the first try; a Config also meant the client's own timeouts, not the defaults mode's.
        self._client = aws_credentials.make_client("s3vectors", self.region, credentials,
                                                   retry=aws.RetryPolicy(aws.STANDARD, max_retries + 1),
                                                   explicit_timeouts=True)

    # ----- indexes -----------------------------------------------------------------------

    async def create_index(self, name: str, dimensions: int, metric: str = "cosine", **kwargs: Any) -> Dict[str, Any]:
        if metric not in METRICS:
            raise KirakException(
                f"S3 Vectors supports metric {' or '.join(METRICS)}, not '{metric}'",
                code="INVALID_PARAMS", status_code=400, details={"field": "metric"},
            )
        request: Dict[str, Any] = {
            "vectorBucketName": self.bucket,
            "indexName": name,
            "dataType": DATA_TYPE,
            "dimension": dimensions,
            "distanceMetric": metric,
        }
        if self.non_filterable_keys:
            request["metadataConfiguration"] = {"nonFilterableMetadataKeys": self.non_filterable_keys}
        problems = [aws.not_an_int("dimension", dimensions) or aws.too_small("dimension", dimensions, 1)]
        problems += [_name(f"metadataConfiguration.nonFilterableMetadataKeys[{i}]", key, 1)
                     for i, key in enumerate(self.non_filterable_keys)]
        await self._call("CreateIndex", request, *problems)
        return await self._get_index(name)

    async def delete_index(self, name: str) -> None:
        await self._call("DeleteIndex", {"vectorBucketName": self.bucket, "indexName": name})

    async def list_indexes(self) -> List[Dict[str, Any]]:
        names: List[str] = []
        request: Dict[str, Any] = {"vectorBucketName": self.bucket, "maxResults": LIST_PAGE_SIZE}
        while True:
            page = await self._call("ListIndexes", request)
            names.extend(item["indexName"] for item in page.get("indexes", []))
            if not page.get("nextToken"):
                break
            request["nextToken"] = page["nextToken"]
        # The listing has no dimension or metric; describe each index for the full picture.
        return [await self._get_index(name) for name in names]

    async def describe_index(self, name: str) -> Dict[str, Any]:
        return await self._get_index(name)

    async def _get_index(self, name: str) -> Dict[str, Any]:
        index = (await self._call("GetIndex", {"vectorBucketName": self.bucket, "indexName": name}))["index"]
        return {
            "name": index["indexName"],
            "dimensions": index["dimension"],
            "metric": index["distanceMetric"],
            # An S3 Vectors index takes vectors as soon as it is created
            "ready": True,
            "arn": index["indexArn"],
        }

    # ----- vectors -----------------------------------------------------------------------

    async def upsert(self, index: str, vectors: List[Dict[str, Any]], namespace: Optional[str] = None) -> Dict[str, Any]:
        self._no_namespace(namespace)
        for start in range(0, len(vectors), MAX_PUT):
            batch = [self._put_vector(v) for v in vectors[start:start + MAX_PUT]]
            await self._call("PutVectors", {"vectorBucketName": self.bucket, "indexName": index, "vectors": batch},
                             *(_name(f"vectors[{i}].key", v["key"], 1) for i, v in enumerate(batch)))
        return {"upserted": len(vectors)}

    async def delete(
        self,
        index: str,
        ids: Optional[List[str]] = None,
        filter: Optional[Dict[str, Any]] = None,
        namespace: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._no_namespace(namespace)
        if filter is not None or ids is None:
            raise KirakException(
                "S3 Vectors deletes by 'ids' only; it has no delete by filter",
                code="INVALID_PARAMS", status_code=400, details={"field": "filter"},
            )
        for start in range(0, len(ids), MAX_DELETE):
            keys = ids[start:start + MAX_DELETE]
            await self._call("DeleteVectors", {"vectorBucketName": self.bucket, "indexName": index, "keys": keys},
                             *_keys(keys))
        return {"deleted": len(ids)}

    async def fetch(self, index: str, ids: List[str], namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        self._no_namespace(namespace)
        found: Dict[str, Dict[str, Any]] = {}
        for start in range(0, len(ids), MAX_GET):
            keys = ids[start:start + MAX_GET]
            page = await self._call("GetVectors", {"vectorBucketName": self.bucket, "indexName": index, "keys": keys,
                                                   "returnData": True, "returnMetadata": True}, *_keys(keys))
            for item in page.get("vectors", []):
                found[item["key"]] = {
                    "id": item["key"],
                    "values": (item.get("data") or {}).get("float32"),
                    "metadata": item.get("metadata"),
                }
        return [found[i] for i in ids if i in found]

    async def query(
        self,
        index: str,
        vector: List[float],
        top_k: int = 10,
        filter: Optional[Dict[str, Any]] = None,
        namespace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Matches carry "distance" (lower is closer) and "score": for cosine, 1 - distance (the
        cosine similarity, as Pinecone reports it); for euclidean, the distance itself.
        """
        self._no_namespace(namespace)
        request: Dict[str, Any] = {
            "vectorBucketName": self.bucket,
            "indexName": index,
            "topK": top_k,
            "queryVector": {"float32": [float(x) for x in vector]},
            "returnMetadata": True,
            "returnDistance": True,
        }
        if filter:
            request["filter"] = filter
        result = await self._call("QueryVectors", request, aws.not_an_int("topK", top_k) or aws.too_small("topK", top_k, 1))
        cosine = result.get("distanceMetric") == "cosine"
        return [
            {
                "id": item["key"],
                "score": (1.0 - item["distance"]) if cosine else item["distance"],
                "distance": item["distance"],
                "metadata": item.get("metadata"),
            }
            for item in result.get("vectors", [])
        ]

    # ----- credential check --------------------------------------------------------------

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Gets the configured vector bucket: valid credentials, the bucket, and read access.
        S3 Vectors exists in a limited set of regions: elsewhere it is unreachable."""
        bucket = f"vector bucket '{self.bucket}'"
        _, failure = await aws_call(lambda: self._call_aws("GetVectorBucket", {"vectorBucketName": self.bucket}),
                                    f"S3 Vectors in region '{self.region}'", bucket)
        if failure:
            return failure
        return CheckResult.ok(f"The {bucket} is readable", bucket=self.bucket, region=self.region)

    # ----- helpers -----------------------------------------------------------------------

    @staticmethod
    def _put_vector(vector: Dict[str, Any]) -> Dict[str, Any]:
        item: Dict[str, Any] = {"key": vector["id"], "data": {"float32": [float(x) for x in vector["values"]]}}
        if vector.get("metadata"):
            item["metadata"] = vector["metadata"]
        return item

    @staticmethod
    def _no_namespace(namespace: Optional[str]) -> None:
        if namespace is not None:
            raise KirakException(
                "S3 Vectors has no namespaces; use a metadata filter or a separate index",
                code="INVALID_PARAMS", status_code=400, details={"field": "namespace"},
            )

    async def _call_aws(self, operation: str, request: Dict[str, Any], *problems: Optional[str]) -> Dict[str, Any]:
        """One S3 Vectors call (POST /<operation>), refused first as botocore's parameter check did."""
        names = [_name("vectorBucketName", request["vectorBucketName"], MIN_NAME_LENGTH)]
        if "indexName" in request:
            names.append(_name("indexName", request["indexName"], MIN_NAME_LENGTH))
        aws.validate(*names, *problems)
        return await self._client.rest_json(operation, f"/{operation}", request, errors=ERRORS[operation])

    async def _call(self, operation: str, request: Dict[str, Any], *problems: Optional[str]) -> Dict[str, Any]:
        """An S3 Vectors call with AWS errors translated."""
        try:
            return await self._call_aws(operation, request, *problems)
        except aws.ClientError as exc:
            raise self._translate(exc, request.get("indexName")) from exc
        except aws.EndpointConnectionError as exc:
            raise provider_error(
                STORE_ERROR, KIND_UNAVAILABLE,
                reason=f"could not reach S3 Vectors in region '{self.region}'; it is available in a limited set "
                       f"of regions, check the region in kirak.json",
            ) from exc

    def _translate(self, exc: Any, index: Optional[str]) -> KirakException:
        error = exc.response.get("Error", {})
        code, message = error.get("Code", ""), error.get("Message", str(exc))
        if code == "NotFoundException":
            # Also raised for a missing bucket; AWS's message says which.
            return KirakException(f"S3 Vectors: {message}", code="VECTOR_INDEX_NOT_FOUND", status_code=404,
                                  details={"index": index, "bucket": self.bucket})
        if code == "ConflictException":
            return KirakException(f"S3 Vectors: {message}", code="VECTOR_INDEX_EXISTS", status_code=409,
                                  details={"index": index})
        return provider_error(STORE_ERROR, aws_error_kind(code, aws_http_status(exc)), reason=message, provider_code=code)


def _name(param: str, value: Any, minimum: int) -> Optional[str]:
    return aws.not_a_string(param, value) or aws.too_short(param, value, minimum)


def _keys(keys: List[Any]) -> List[Optional[str]]:
    return [_name(f"keys[{i}]", key, 1) for i, key in enumerate(keys)]
