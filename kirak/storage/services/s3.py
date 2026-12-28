# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AWS S3 storage provider."""

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import unquote_plus

from kirak.catalog.specs import storage as _specs
from kirak.core import aws, aws_credentials
from kirak.core.exceptions import ConfigurationError
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED
from kirak.core.provider_check import CheckResult, aws_call, aws_error_kind, aws_http_status

from ..providers.base import StorageProvider

# Object written and deleted by check(write=True).
CHECK_OBJECT_PREFIX = ".kirak-check-"

# Canned ACLs an upload may set; the others (authenticated-read, bucket-owner-*, ...)
# have no use for app uploads.
ALLOWED_ACLS = ("private", "public-read")

# Modeled errors of the operations used (botocore's S3 model); none is retryable.
PUT_OBJECT_ERRORS = dict.fromkeys(("InvalidRequest", "InvalidWriteOffset", "TooManyParts", "EncryptionTypeMismatch"))
LIST_OBJECTS_ERRORS = {"NoSuchBucket": None}
NO_ERRORS: Dict[str, Optional[bool]] = {}


class AwsS3Provider(StorageProvider):
    """
    AWS S3 storage provider, on Kirak's own AWS client (kirak.core.aws).

    Config keys: aws_bucket (required), aws_region, endpoint_url, public_url, acl;
    access_key and secret_key are secrets read from env (both optional: without them the
    AWS default credential chain finds the keys, as boto3's did).

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "aws"
    SECRET_FIELDS = _specs.AWS.secret_fields
    CHECK_LABEL = "S3"  # the service named in check() messages

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        super().__init__(config, storage)
        self._require("aws_bucket")
        if bool(config.get("access_key")) != bool(config.get("secret_key")):
            self._require("access_key", "secret_key")  # both or neither; AWS would refuse it less clearly
        self.acl = config.get("acl")
        if self.acl and self.acl not in ALLOWED_ACLS:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' has acl '{self.acl}'; use one of: {', '.join(ALLOWED_ACLS)}",
                config_key=f"storage.providers.{self.instance_name}.acl",
            )
        self.bucket = config["aws_bucket"]
        self.region = config.get("aws_region", "us-east-1")
        try:
            aws.check_region(self.region)
        except aws.InvalidRegionError:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' has aws_region '{self.region}', which is not a region name",
                config_key=f"storage.providers.{self.instance_name}.aws_region",
            ) from None
        if config.get("access_key"):
            credentials = aws_credentials.static_credentials(config["access_key"], config["secret_key"])
        else:
            credentials = aws_credentials.credential_source(self.region)
        self._credentials = credentials
        endpoint_url = config.get("endpoint_url")  # None for real AWS
        # boto3 was given a Config (signature_version="s3v4"), so its timeouts were not the defaults mode's.
        self._settings = aws_credentials.client_settings("s3", self.region, endpoint_url=endpoint_url,
                                                         explicit_timeouts=True)
        self._client = aws_credentials.make_client("s3", self.region, credentials, endpoint_url=endpoint_url,
                                                   explicit_timeouts=True)

    def error_code(self, exc: Exception) -> Optional[str]:
        if isinstance(exc, aws.ClientError):
            return exc.response.get("Error", {}).get("Code") or None
        return None

    def error_kind(self, exc: Exception) -> str:
        if isinstance(exc, aws.ClientError):
            return aws_error_kind(self.error_code(exc) or "", aws_http_status(exc))
        # Connection failures, timeouts and missing credentials (botocore's BotoCoreError).
        return KIND_UNAVAILABLE if isinstance(exc, aws.AwsError) else KIND_UNEXPECTED

    async def _url_for(self, path: str, expires: Optional[int] = None) -> str:
        """The URL a caller uses: a presigned URL that expires for a private instance (or
        whenever expires is given), the permanent public URL for a public one."""
        if self.is_private or expires:
            return await self._presigned_get(path.lstrip("/"), expires or self._signed_url_ttl())
        return self._public_url(path)

    async def _presigned_get(self, key: str, expires: int) -> str:
        """A presigned GetObject URL, as generate_presigned_url gave it."""
        aws.validate(aws.too_short("Key", key, 1))
        endpoint = self._client.s3_endpoint(self.bucket, presign=True)
        credentials = await self._credentials()
        if credentials is None:
            raise aws.NoCredentialsError()
        url = aws.join_url(endpoint.url, "/" + aws.encode_key(key))
        return aws.presign_s3(url, credentials=credentials, region=endpoint.signing_region,
                              service=endpoint.signing_name, expires=expires)

    def _public_url(self, path: str) -> str:
        """Return the public URL for an S3 object."""
        public_url = self.config.get("public_url")
        if public_url:
            # CDN or custom domain in front of the bucket
            return f"{public_url.rstrip('/')}/{path.lstrip('/')}"
        endpoint = self.config.get("endpoint_url")
        if endpoint:
            # Custom endpoint (Wasabi, MinIO, etc.)
            return f"{endpoint.rstrip('/')}/{self.bucket}/{path.lstrip('/')}"
        return f"https://{self.bucket}.s3.{self.region}.amazonaws.com/{path.lstrip('/')}"

    async def _put(self, key: str, body: bytes, content_type: Optional[str] = None, acl: Optional[str] = None) -> None:
        aws.validate(aws.too_short("Key", key, 1))
        headers = {}
        if acl:
            headers["x-amz-acl"] = acl
        if content_type is not None:
            headers["Content-Type"] = content_type
        await self._client.s3("PutObject", "PUT", self.bucket, key, headers=headers, body=body,
                              checksum=self._settings.request_checksum_calculation == "when_supported",
                              payload_signing=self._settings.payload_signing_enabled, errors=PUT_OBJECT_ERRORS)

    async def _delete(self, key: str) -> None:
        aws.validate(aws.too_short("Key", key, 1))
        await self._client.s3("DeleteObject", "DELETE", self.bucket, key,
                              payload_signing=self._settings.payload_signing_enabled, errors=NO_ERRORS)

    async def upload(
        self,
        file_bytes: bytes,
        path: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        await self._put(path.lstrip("/"), file_bytes, content_type, self.acl)
        return await self._url_for(path)

    async def delete(self, path: str) -> bool:
        await self._delete(path.lstrip("/"))
        return True

    async def get_url(self, path: str, expires: Optional[int] = None) -> str:
        return await self._url_for(path, expires)

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists at most one object, which needs valid credentials, the bucket and list
        permission (list_files uses it); with write=True, also puts and deletes one object."""
        bucket = f"bucket '{self.bucket}'"
        key = f"{CHECK_OBJECT_PREFIX}{uuid.uuid4().hex}"
        calls = [lambda: self._list_page([("max-keys", 1)])]
        if write:
            calls += [lambda: self._put(key, b"kirak check"), lambda: self._delete(key)]
        for call in calls:
            _, failure = await aws_call(call, self.CHECK_LABEL, bucket)
            if failure:
                return failure
        action = "listed and written to" if write else "listed"
        return CheckResult.ok(f"The {bucket} can be {action}", bucket=self.bucket)

    async def list_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        # One ListObjectsV2 call returns at most 1000 keys; the paginator followed the token.
        results = []
        params = [("prefix", prefix.lstrip("/"))]
        token = None
        while True:
            page = await self._list_page(params + ([("continuation-token", token)] if token else []))
            for obj in page["contents"]:
                results.append({
                    "path": obj["Key"],
                    "size": obj["Size"],
                    "url": await self._url_for(obj["Key"]),
                    "last_modified": obj["LastModified"].isoformat(),
                })
            next_token = page["next_token"]
            if not page["truncated"] or not next_token:
                return results
            if next_token == token:
                raise RuntimeError(f"The same next token was received twice: {{'ContinuationToken': '{token}'}}")
            token = next_token

    async def _list_page(self, params: List[Any]) -> Dict[str, Any]:
        """One ListObjectsV2 page, its keys decoded (handlers.py decode_list_object_v2)."""
        response = await self._client.s3("ListObjectsV2", "GET", self.bucket,
                                         query=[("list-type", "2"), *params, ("encoding-type", "url")],
                                         payload_signing=self._settings.payload_signing_enabled,
                                         errors=LIST_OBJECTS_ERRORS)
        root = response.xml()
        decode = root.findtext("EncodingType") == "url"
        contents = []
        for node in root.findall("Contents"):
            key = node.findtext("Key") or ""
            contents.append({"Key": unquote_plus(key) if decode else key,
                             "Size": int(node.findtext("Size") or 0),
                             "LastModified": _timestamp(node.findtext("LastModified") or "")})
        return {"contents": contents, "truncated": (root.findtext("IsTruncated") or "").lower() == "true",
                "next_token": root.findtext("NextContinuationToken")}


def _timestamp(value: str) -> datetime:
    """botocore's timestamp parser for S3's ISO 8601 times, in UTC."""
    return aws_credentials.parse_time(value)
