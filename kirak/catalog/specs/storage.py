# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Storage module and its built-in providers."""
from typing import Any, Dict, Tuple

from kirak.catalog.types import (
    ARRAY,
    BOOLEAN,
    DESTRUCTIVE,
    INTEGER,
    OBJECT,
    READ,
    STRING,
    WRITE,
    EnvVarSpec,
    ErrorCodeSpec,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
    ProviderKindSpec,
    ProviderSpec,
    SecretSpec,
    SettingSpec,
)

_S3_SECRETS = (
    SecretSpec("access_key", "Access key ID. Optional: the AWS default credential chain is used when unset.",
               required=False),
    SecretSpec("secret_key", "Secret access key. Set together with the access key.", required=False),
)
# S3-compatible services without a default credential chain.
_S3_REQUIRED_SECRETS = (
    SecretSpec("access_key", "Access key ID."),
    SecretSpec("secret_key", "Secret access key."),
)
# Carried by every storage instance of every type: public vs private serving.
_VISIBILITY = SettingSpec(
    "visibility", STRING,
    "public or private. private (the default): get_url returns a signed URL that expires "
    "after storage.signed_url_ttl, and a local instance serves files only through a "
    "signature-checked route; nobody can read a file by guessing its path. public: get_url "
    "returns a permanent, unauthenticated URL, and a local instance serves its directory as "
    "static files. Choose public deliberately for assets meant to be world-readable.",
    default="private",
)

# Read by AwsS3Provider, so every S3-type spec lists them (R2 and Spaces with their own wording).
_S3_URL_SETTINGS = (
    SettingSpec("public_url", STRING, "Base URL of returned file URLs, e.g. a CDN or custom domain in front of "
                                      "the bucket. Unset: the bucket's own URL."),
    SettingSpec("acl", STRING, "Canned ACL set on each upload: private or public-read. Unset: none is sent, "
                               "as buckets with ACLs disabled (the AWS default) require."),
)

LOCAL = ProviderSpec(
    type="local",
    summary="Files on the app's own disk, served at /media/<instance name>.",
    class_path="kirak.storage.services.local:LocalProvider",
    verifies="upload_dir is (or can be created) readable and writable where the check runs",
    settings=(
        SettingSpec("upload_dir", STRING, "Directory uploads are written to. Two local instances need different ones.",
                    default="assets/media"),
        _VISIBILITY,
    ),
)
AWS = ProviderSpec(
    type="aws",
    website="https://aws.amazon.com/s3/",
    summary="Amazon S3, or any S3-compatible service through endpoint_url.",
    class_path="kirak.storage.services.s3:AwsS3Provider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("aws_bucket", STRING, "Bucket name.", required=True),
        SettingSpec("aws_region", STRING, "Bucket region.", default="us-east-1"),
        SettingSpec("endpoint_url", STRING, "Custom S3 endpoint; leave unset for AWS."),
        *_S3_URL_SETTINGS,
        _VISIBILITY,
    ),
    secrets=_S3_SECRETS,
)
WASABI = ProviderSpec(
    type="wasabi",
    website="https://wasabi.com/",
    summary="Wasabi object storage (S3-compatible).",
    class_path="kirak.storage.services.wasabi:WasabiProvider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("aws_bucket", STRING, "Bucket name.", required=True),
        SettingSpec("aws_region", STRING, "Bucket region.", default="us-east-1"),
        SettingSpec("endpoint_url", STRING, "Wasabi endpoint.", default="https://s3.wasabisys.com"),
        *_S3_URL_SETTINGS,
        _VISIBILITY,
    ),
    secrets=_S3_SECRETS,
)

R2 = ProviderSpec(
    type="r2",
    website="https://www.cloudflare.com/products/r2/",
    summary="Cloudflare R2 (S3-compatible). Returned URLs are public only through public_url.",
    class_path="kirak.storage.services.r2:R2Provider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("account_id", STRING, "Cloudflare account id (32 hex characters); sets the endpoint.",
                    required=True),
        SettingSpec("aws_bucket", STRING, "Bucket name.", required=True),
        SettingSpec("jurisdiction", STRING, "Where the bucket's data is kept: default, eu or fedramp. Must match "
                                            "the bucket.", default="default"),
        SettingSpec("aws_region", STRING, "Leave unset: R2 ignores it.", default="auto"),
        SettingSpec("endpoint_url", STRING, "Leave unset: built from account_id and jurisdiction."),
        SettingSpec("public_url", STRING, "Base URL of returned file URLs: the bucket's r2.dev subdomain or a custom "
                                          "domain bound to it. Unset: URLs point at the S3 endpoint, which is "
                                          "never public; use get_url with expires."),
        SettingSpec("acl", STRING, "Leave unset: R2 has no object ACLs, so setting it is an error."),
        _VISIBILITY,
    ),
    secrets=_S3_REQUIRED_SECRETS,
)
SPACES = ProviderSpec(
    type="spaces",
    website="https://www.digitalocean.com/products/spaces",
    summary="DigitalOcean Spaces (S3-compatible).",
    class_path="kirak.storage.services.spaces:SpacesProvider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("aws_bucket", STRING, "Space (bucket) name.", required=True),
        SettingSpec("aws_region", STRING, "Datacenter region of the Space, e.g. nyc3 or fra1; sets the endpoint.",
                    required=True),
        SettingSpec("endpoint_url", STRING, "Leave unset: https://<aws_region>.digitaloceanspaces.com."),
        SettingSpec("public_url", STRING, "Base URL of returned file URLs, e.g. the Spaces CDN "
                                          "https://<bucket>.<region>.cdn.digitaloceanspaces.com or a custom domain. "
                                          "Unset: https://<bucket>.<region>.digitaloceanspaces.com."),
        SettingSpec("acl", STRING, "Canned ACL set on each upload: public-read (files readable by URL) or private.",
                    default="public-read"),
        _VISIBILITY,
    ),
    secrets=_S3_REQUIRED_SECRETS,
)
CUBBIT = ProviderSpec(
    type="cubbit",
    website="https://www.cubbit.io/",
    summary="Cubbit DS3, European geo-distributed object storage (S3-compatible).",
    class_path="kirak.storage.services.cubbit:CubbitProvider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("aws_bucket", STRING, "Bucket name.", required=True),
        SettingSpec("aws_region", STRING, "Signing region.", default="eu-west-1"),
        SettingSpec("endpoint_url", STRING, "Cubbit endpoint; https://s3.<tenant>.cubbit.eu for a custom tenant.",
                    default="https://s3.cubbit.eu"),
        *_S3_URL_SETTINGS,
        _VISIBILITY,
    ),
    secrets=_S3_REQUIRED_SECRETS,
)

OVH = ProviderSpec(
    type="ovh",
    website="https://www.ovhcloud.com/en/public-cloud/object-storage/",
    summary="OVHcloud Object Storage (S3-compatible).",
    class_path="kirak.storage.services.ovh:OvhProvider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("aws_bucket", STRING, "Bucket name.", required=True),
        SettingSpec("aws_region", STRING, "Region code in lower case, e.g. gra, sbg, de, uk or eu-west-par; sets "
                                          "the endpoint.", required=True),
        SettingSpec("endpoint_url", STRING, "Leave unset: https://s3.<aws_region>.io.cloud.ovh.net."),
        SettingSpec("public_url", STRING, "Base URL of returned file URLs, e.g. a CDN or custom domain. Unset: "
                                          "https://<bucket>.s3.<region>.io.cloud.ovh.net."),
        SettingSpec("acl", STRING, "Canned ACL set on each upload: private or public-read. Unset: none is sent "
                                   "(files are private unless a bucket policy makes them public)."),
        _VISIBILITY,
    ),
    secrets=_S3_REQUIRED_SECRETS,
)
B2 = ProviderSpec(
    type="b2",
    website="https://www.backblaze.com/cloud-storage",
    summary="Backblaze B2 (S3-compatible).",
    class_path="kirak.storage.services.b2:B2Provider",
    verifies="ListObjectsV2 (MaxKeys=1); with write, PutObject and DeleteObject of one object",
    pip_extra="storage",
    settings=(
        SettingSpec("aws_bucket", STRING, "Bucket name.", required=True),
        SettingSpec("aws_region", STRING, "Region of the bucket's S3 endpoint, e.g. us-west-004; sets the "
                                          "endpoint.", required=True),
        SettingSpec("endpoint_url", STRING, "Leave unset: https://s3.<aws_region>.backblazeb2.com."),
        SettingSpec("public_url", STRING, "Base URL of returned file URLs, e.g. a CDN or the bucket's friendly URL "
                                          "https://f004.backblazeb2.com/file/<bucket>. Unset: "
                                          "https://s3.<region>.backblazeb2.com/<bucket>, public when the bucket is."),
        SettingSpec("acl", STRING, "Leave unset: B2 sets ACLs per bucket, so setting it is an error."),
        _VISIBILITY,
    ),
    secrets=(
        SecretSpec("access_key", "Application key ID (keyID)."),
        SecretSpec("secret_key", "Application key (applicationKey)."),
    ),
)
GCS = ProviderSpec(
    type="gcs",
    website="https://cloud.google.com/storage",
    summary="Google Cloud Storage, with a service account key or Application Default Credentials.",
    class_path="kirak.storage.services.gcs:GcsProvider",
    verifies="objects.list (maxResults=1); with write, objects.insert and objects.delete of one object; "
             "under ADC with signing_service_account, IAM signBlob of one URL",
    pip_extra="storage-gcs",
    install_check="google.cloud.storage",
    settings=(
        SettingSpec("bucket", STRING, "Bucket name.", required=True),
        SettingSpec("project_id", STRING, "Project id. Unset: the key's project, or the ADC project."),
        SettingSpec("public_url", STRING, "Base URL of returned file URLs, e.g. a Cloud CDN or load balancer domain. "
                                          "Unset: https://storage.googleapis.com/<bucket>, readable only if the "
                                          "bucket grants allUsers read."),
        SettingSpec("signing_service_account", STRING, "Service account email that signs URLs (get_url with "
                                                       "expires) under Application Default Credentials; the app's "
                                                       "identity needs iam.serviceAccounts.signBlob on it. Not "
                                                       "needed with credentials_json."),
        _VISIBILITY,
    ),
    secrets=(
        SecretSpec("credentials_json", "Service account key file contents (JSON). Optional: Application Default "
                                       "Credentials are used when unset.", required=False),
    ),
)

_AZURE_CONNECTION_STRING = SecretSpec(
    "connection_string", "Storage account connection string. Optional: account_name with account_key, or the "
                         "app's Azure identity, is used when unset.", required=False)
_AZURE_ACCOUNT_KEY = SecretSpec(
    "account_key", "Storage account access key, used with account_name. Optional: without it the app's Azure "
                   "identity (DefaultAzureCredential) is used.", required=False)


def azure_secrets(root: Any, cfg: Dict[str, Any]) -> Tuple[SecretSpec, ...]:
    """An instance without account_name connects only with a connection string, so it requires one."""
    if str(cfg.get("account_name") or "").strip():
        return (_AZURE_CONNECTION_STRING, _AZURE_ACCOUNT_KEY)
    return (SecretSpec("connection_string", "Storage account connection string. Required: account_name is not set."),
            _AZURE_ACCOUNT_KEY)


AZURE = ProviderSpec(
    type="azure",
    website="https://azure.microsoft.com/products/storage/blobs",
    summary="Azure Blob Storage, with a connection string, an account key or the app's Azure identity.",
    class_path="kirak.storage.services.azure:AzureBlobProvider",
    verifies="List Blobs (maxresults=1); with write, Put Blob and Delete Blob of one blob; under an Azure "
             "identity, Get User Delegation Key",
    pip_extra="storage-azure",
    install_check="azure.storage.blob",
    settings=(
        SettingSpec("container", STRING, "Container name.", required=True),
        SettingSpec("account_name", STRING, "Storage account name. Required unless connection_string is set."),
        SettingSpec("account_url", STRING, "Blob endpoint, for sovereign clouds or Azurite. Unset: "
                                           "https://<account_name>.blob.core.windows.net."),
        SettingSpec("public_url", STRING, "Base URL of returned file URLs, e.g. an Azure Front Door or CDN domain. "
                                          "Unset: the blob's own URL, readable only if the container allows "
                                          "anonymous blob access."),
        _VISIBILITY,
    ),
    secrets=(_AZURE_CONNECTION_STRING, _AZURE_ACCOUNT_KEY),
    instance_secrets="kirak.catalog.specs.storage:azure_secrets",
)

PROVIDERS = {spec.type: spec for spec in (LOCAL, AWS, WASABI, R2, SPACES, CUBBIT, OVH, B2, GCS, AZURE)}

_FILE = ParamSpec("file", STRING, "The file's raw bytes.", required=True, format="binary")
_PATH = ParamSpec("path", STRING, "Folder-like path the file is stored under, e.g. avatars/42.", required=True)
_PROVIDER = ParamSpec("provider", STRING, "Provider instance name. Default: the default instance.",
                      instances="storage")

# What each operation answers with: the JSON Schema of the success envelope's `data` (OperationSpec.result).
# openapi.json publishes it as the route's 200 answer and MCP checks a tool's result against it. `examples`
# give API docs and Studio their sample values.
_URL = {"type": "string", "description": "The file's URL: public, or signed for a private instance.",
        "examples": ["https://cdn.example.com/images/articles/abc.jpg"]}
_STORED_PATH = {"type": "string", "description": "The stored path, with the caller's own folder when "
                "storage.user_scoped_paths is on.", "examples": ["images/articles/abc.jpg"]}
_INSTANCE = {"type": "string", "description": "The provider instance that stored it.", "examples": ["main"]}


def _result(properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema

OPERATIONS = (
    OperationSpec(
        "upload_image", "Validate, compress, resize and store an image, with optional thumbnails; returns "
        "the URLs.", effect=WRITE, tool_safe=False,
        params=(
            _FILE,
            ParamSpec("filename", STRING, "Original file name.", default="image.jpg"),
            _PATH,
            ParamSpec("thumbnails", ARRAY, "Thumbnail sizes: [{\"name\", \"width\", \"height\"}], or true for "
                      "storage.default_thumbnails.", items=OBJECT, or_boolean=True),
            _PROVIDER,
        ),
        result=_result({
            "original": _URL,
            "path": _STORED_PATH,
            "provider": _INSTANCE,
            "thumbnails": {"type": "object", "additionalProperties": {"type": "string"},
                           "description": "Each thumbnail's URL by its size name.",
                           "examples": [{"sm": "https://cdn.example.com/images/articles/abc_sm.jpg"}]},
            "processing": {"type": "boolean", "description": "True with storage.thumbnail_mode background: the "
                           "thumbnail URLs are ready once the thumbnails are made."},
        }, required=("original", "path", "provider")),
    ),
    OperationSpec(
        "upload_file", "Validate and store a file; returns its URL, size and MIME type.", effect=WRITE,
        tool_safe=False,
        params=(
            _FILE,
            ParamSpec("filename", STRING, "Original file name.", default="file"),
            _PATH, _PROVIDER,
        ),
        result=_result({
            "url": _URL,
            "path": _STORED_PATH,
            "filename": {"type": "string", "examples": ["report.pdf"]},
            "size": {"type": "integer", "description": "In bytes.", "examples": [48213]},
            "mime_type": {"type": "string", "examples": ["application/pdf"]},
            "provider": _INSTANCE,
        }, required=("url", "path", "filename", "size", "mime_type", "provider")),
    ),
    OperationSpec(
        "delete", "Delete a stored file, and optionally all its thumbnails.", effect=DESTRUCTIVE,
        params=(
            _PATH,
            ParamSpec("with_thumbnails", BOOLEAN, "Also delete every thumbnail of the file, at any size.",
                      default=False),
            _PROVIDER,
        ),
        result=_result({"path": _STORED_PATH}, required=("path",)),
    ),
    OperationSpec(
        "get_url", "The URL of a stored file, or a presigned URL that expires.", effect=READ,
        params=(
            _PATH,
            ParamSpec("expires", INTEGER, "Seconds until a presigned URL expires. Unset: the permanent URL."),
            _PROVIDER,
        ),
        result=_result({"url": _URL}, required=("url",)),
    ),
    OperationSpec(
        "list", "List stored files under a prefix.", effect=READ,
        params=(
            ParamSpec("prefix", STRING, "Folder-like prefix, e.g. avatars/.", default=""),
            _PROVIDER,
        ),
        result=_result({"files": {"type": "array", "items": _result({
            "path": _STORED_PATH,
            "size": {"type": ["integer", "null"], "description": "In bytes.", "examples": [48213]},
            "url": _URL,
            "last_modified": {"type": ["string", "null"], "format": "date-time",
                              "examples": ["2026-08-27T10:11:12+00:00"]},
        }, required=("path",))}}, required=("files",)),
    ),
)

MODULE = ModuleSpec(
    name="storage",
    summary="Image and file uploads through named provider instances, with type and size limits, "
            "compression, resizing and thumbnails.",
    pip_extra="storage",
    install_check="PIL",
    manifest_section="storage",
    hook_model="storage",
    operations=OPERATIONS,
    env_vars=(
        EnvVarSpec("KIRAK_STORAGE_URL_SIGNING_KEY",
                   "Signs the URLs of private local instances (any length). Default: "
                   "KIRAK_AUTH_JWT_SECRET_KEY. A private local instance cannot start without one."),
    ),
    provider_kinds=(
        ProviderKindSpec(
            name="",
            registry_kind="storage",
            manifest_path="storage",
            env_prefix="KIRAK_STORAGE",
            providers=tuple(PROVIDERS.values()),
        ),
    ),
    api_notes=(
        "Needs a signed-in caller: `Authorization: Bearer` with an access token or an API key, or the auth cookie.",
        "The `provider` form field (or query parameter) picks a provider instance; without it "
        "the default instance is used.",
        "Paths are scoped to the caller: a non-admin user's `path` (and `list` prefix) is stored "
        "and looked up under `{user_id}/`. Keep the key or URL an upload returns.",
    ),
    api_settings=("image_allowed_types", "image_max_size", "file_allowed_types", "file_max_size"),
    error_codes=(
        ErrorCodeSpec("STORAGE_ERROR", None, "The storage provider failed to upload, delete, sign a URL for or list files: "
                      "502 when it is down or refuses Kirak's credentials, 400 when it refused the request, "
                      "500 otherwise (details.kind)."),
    ),
)
