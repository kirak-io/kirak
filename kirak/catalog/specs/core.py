# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Facts of the core runtime that are not a module: CRUD operations and lifecycle callbacks.

Field types and field properties are not repeated here: the catalog reads them from
kirak/schemas/model.schema.json.
"""
from kirak.catalog.types import EnvVarSpec, ErrorCodeSpec, LifecycleCallbackSpec

# Every model gets these; each fires before_<op> and after_<op> on the model's name.
CRUD_OPERATIONS = (
    "fetch", "search", "count", "exists", "create", "update", "upsert", "delete", "destroy", "restore",
)

# The engine also answers GraphQL queries; its reads and writes fire the CRUD hooks above.
GRAPHQL_OPERATION = "graphql"

# `error` values any route can answer (kirak/core/exceptions.py, the exception handlers in
# kirak_instance.py, the CRUD rate limiter). Modules list their own in ModuleSpec.error_codes.
# Server misconfiguration (CONFIGURATION_ERROR, PROVIDER_*) is left out: a caller cannot act on it.
CORE_ERROR_CODES = (
    ErrorCodeSpec("VALIDATION_ERROR", 400,
                  "The request, a field value or a GraphQL query is invalid, including a duplicate of a "
                  "`unique` field. A route that refuses a well-formed body it cannot process answers 422 "
                  "with this code (e.g. `/monitoring/alerts/evaluate`, `/scheduler/*`). A request body that "
                  "fails validation lists every invalid field (at most 20) in `details.fields`, each with "
                  "`field`, `code` and `message`; so do a module operation's params that break its spec "
                  "(missing, wrong type, not allowed, or a key the operation does not take)."),
    ErrorCodeSpec("INVALID_JSON", 400, "The request body is not valid JSON."),
    ErrorCodeSpec("AUTHENTICATION_ERROR", 401, "A credential is required or was rejected."),
    ErrorCodeSpec("PERMISSION_DENIED", 403, "The caller's role may not do this, or not on these records or fields."),
    ErrorCodeSpec("DATABASE_READ_ONLY", 403, "The database is read-only (PostgreSQL, set by the host when its storage quota "
                  "is used): writes and logins are refused, reads still work."),
    ErrorCodeSpec("DATABASE_WRITE_DENIED", 403, "The database refused a write: the app's role may not write (PostgreSQL, "
                  "a host revokes it to make the app read-only). Reads still work."),
    ErrorCodeSpec("NOT_FOUND", 404, "No such route, model or record, or a valid token's user no longer exists."),
    ErrorCodeSpec("PAYLOAD_TOO_LARGE", 413, "The request body is over the limit: kirak.json `max_body_mb` (default 10 MB), or on a storage upload route its "
                  "`image_max_size` / `file_max_size` plus 1 MB. The message names the limit in bytes."),
    ErrorCodeSpec("RATE_LIMIT_EXCEEDED", 429, "Too many requests; retry after the `Retry-After` header's seconds."),
    ErrorCodeSpec("LISTING_NOT_SUPPORTED", 501,
                  "The admin API cannot list the rate-limit counters here (a Redis that refuses SCAN, as one shared "
                  "by several apps may). Get or reset one counter by its key instead."),
    ErrorCodeSpec("DATABASE_ERROR", 500, "The database operation failed; the details are logged, not returned."),
    ErrorCodeSpec("INTERNAL_ERROR", 500, "An unexpected server error."),
    ErrorCodeSpec("TENANT_MEMBERSHIPS_LIMIT", 500, "The caller has as many tenant memberships as one read returns (the membership table's max_limit), so their list could be incomplete; the request is refused rather than run with a cut list."),
    ErrorCodeSpec("SERVICE_UNAVAILABLE", 503, "A backing service (Redis) could not be reached; retry later."),
    ErrorCodeSpec("HTTP_ERROR", None, "Any other HTTP error; see `statusCode`."),
)

LIFECYCLE_CALLBACKS = (
    LifecycleCallbackSpec(
        name="on_kirak_ready",
        signature="on_kirak_ready(kirak) -- sync or async",
        fires="after Kirak.connect() completes, before routers are mounted",
        passed_to="create_kirak_app(on_kirak_ready=...)",
    ),
    LifecycleCallbackSpec(
        name="on_auth_ready",
        signature="on_auth_ready(auth) -- sync or async",
        fires="after the auth module is initialized, before its routers are mounted (auth-only apps)",
        passed_to="create_auth_app(on_auth_ready=...)",
    ),
)

# database.type -> (pip extra, driver package). The driver is not in plain `kirak`, except
# SQLite's (the standard library sqlite3 module).
DEFAULT_DATABASE_TYPE = "mysql"
# `kirak new --database` default: a SQLite file needs no database server before the first request.
NEW_PROJECT_DATABASE_TYPE = "sqlite"
DATABASE_DRIVERS = {
    "mysql": ("mysql", "asyncmy"),
    "postgres": ("postgres", "asyncpg"),
    "postgresql": ("postgres", "asyncpg"),
    "sqlite": (None, None),
}

# Environment variables the core runtime reads, whatever modules are enabled.
ENV_VARS = (
    EnvVarSpec(
        "DB_PASSWORD",
        "Database password; every other database setting is in kirak.json \"database\".",
        default="",
    ),
    EnvVarSpec(
        "KIRAK_REDIS_URL",
        "Redis URL. When set, rate limiting, used one-time sign-in codes and nonces, OTP storage "
        "and model caching use Redis instead of the database.",
    ),
)

# AWS's own variables, read by Kirak's AWS client (kirak/core/aws_credentials.py) as the AWS
# SDKs read them (docs/reference/aws-credentials.md), when an AWS provider has no keys in Kirak: set by the platform (ECS, EKS, Lambda)
# or by the developer, never Kirak settings. Kept out of env_requirements, `kirak env` and
# `kirak env push`, like CLI_ENV_VARS.
AWS_ENV_VARS = (
    EnvVarSpec("AWS_ACCESS_KEY_ID", "Access key ID of the environment source."),
    EnvVarSpec("AWS_SECRET_ACCESS_KEY", "Secret access key of the environment source."),
    EnvVarSpec("AWS_SESSION_TOKEN", "Session token of temporary keys in the environment."),
    EnvVarSpec(
        "AWS_SECURITY_TOKEN",
        "Session token too; wins over AWS_SESSION_TOKEN when both are set.",
    ),
    EnvVarSpec(
        "AWS_CREDENTIAL_EXPIRATION",
        "ISO 8601 expiry of the keys in the environment.", secret=False,
    ),
    EnvVarSpec("AWS_ACCOUNT_ID", "Account ID of the keys in the environment.", secret=False),
    EnvVarSpec("AWS_PROFILE", "Profile to use from the config files.", secret=False),
    EnvVarSpec("AWS_DEFAULT_PROFILE", "Profile to use; wins over AWS_PROFILE.", secret=False),
    EnvVarSpec("AWS_CONFIG_FILE", "Path of the config file (default ~/.aws/config).", secret=False),
    EnvVarSpec(
        "AWS_SHARED_CREDENTIALS_FILE",
        "Path of the credentials file (default ~/.aws/credentials).", secret=False,
    ),
    EnvVarSpec("AWS_CREDENTIAL_FILE", "Path of an EC2-style credentials file.", secret=False),
    EnvVarSpec(
        "BOTO_CONFIG",
        "Path of a boto2 config file, still read by the credential chain.", secret=False,
    ),
    EnvVarSpec("AWS_ROLE_ARN", "Role to assume with a web identity token.", secret=False),
    EnvVarSpec("AWS_ROLE_SESSION_NAME", "Session name of that role.", secret=False),
    EnvVarSpec(
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "File holding the web identity token (EKS IRSA).", secret=False,
    ),
    EnvVarSpec(
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "Path of the ECS container credential endpoint (set by ECS).", secret=False,
    ),
    EnvVarSpec(
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "URL of a container credential endpoint (EKS Pod Identity).", secret=False,
    ),
    EnvVarSpec("AWS_CONTAINER_AUTHORIZATION_TOKEN", "Token for that endpoint."),
    EnvVarSpec("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", "File holding that token.", secret=False),
    EnvVarSpec("AWS_EC2_METADATA_DISABLED", "\"true\" skips EC2 instance metadata.", secret=False),
    EnvVarSpec("AWS_EC2_METADATA_SERVICE_ENDPOINT", "Instance metadata address.", secret=False),
    EnvVarSpec(
        "AWS_EC2_METADATA_SERVICE_ENDPOINT_MODE",
        "IPv4 or IPv6 instance metadata address.", secret=False,
    ),
    EnvVarSpec(
        "AWS_EC2_METADATA_V1_DISABLED",
        "\"true\" refuses instance metadata without a session token.", secret=False,
    ),
    EnvVarSpec(
        "AWS_IMDS_USE_IPV6",
        "Older form of the IPv6 metadata address setting.", secret=False,
    ),
    EnvVarSpec(
        "AWS_METADATA_SERVICE_TIMEOUT",
        "Seconds to wait for instance or container metadata (default 1).", secret=False,
    ),
    EnvVarSpec(
        "AWS_METADATA_SERVICE_NUM_ATTEMPTS",
        "Tries of instance or container metadata (default 1).", secret=False,
    ),
    EnvVarSpec(
        "AWS_REGION",
        "Region for calls besides the provider's own (STS, SSO).", secret=False,
    ),
    EnvVarSpec("AWS_DEFAULT_REGION", "Region, when AWS_REGION is not set.", secret=False),
    EnvVarSpec("AWS_EXECUTION_ENV", "Set by AWS Lambda and ECS; names the runtime.", secret=False),
    EnvVarSpec("AWS_ENDPOINT_URL", "Endpoint for every AWS service.", secret=False),
    EnvVarSpec(
        "AWS_ENDPOINT_URL_<SERVICE>",
        "Endpoint for one service (AWS_ENDPOINT_URL_S3, _SES, _SNS, _S3VECTORS, _STS).", secret=False,
    ),
    EnvVarSpec(
        "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS",
        "\"true\" ignores the endpoint variables and settings.", secret=False,
    ),
    EnvVarSpec("AWS_USE_FIPS_ENDPOINT", "\"true\" uses FIPS endpoints.", secret=False),
    EnvVarSpec(
        "AWS_USE_DUALSTACK_ENDPOINT",
        "\"true\" uses dual-stack (IPv6) endpoints.", secret=False,
    ),
    EnvVarSpec(
        "AWS_STS_REGIONAL_ENDPOINTS",
        "\"legacy\" or \"regional\" STS endpoint (default regional).", secret=False,
    ),
    EnvVarSpec(
        "AWS_S3_US_EAST_1_REGIONAL_ENDPOINT",
        "\"regional\" uses s3.us-east-1.amazonaws.com in us-east-1.", secret=False,
    ),
    EnvVarSpec(
        "AWS_S3_USE_ARN_REGION",
        "\"true\" signs for the region in an access point ARN.", secret=False,
    ),
    EnvVarSpec(
        "AWS_S3_DISABLE_MULTIREGION_ACCESS_POINTS",
        "\"true\" refuses multi-region access points.", secret=False,
    ),
    EnvVarSpec(
        "AWS_S3_DISABLE_EXPRESS_SESSION_AUTH",
        "\"true\" signs directory buckets for s3express.", secret=False,
    ),
    EnvVarSpec("AWS_RETRY_MODE", "standard (default), legacy or adaptive.", secret=False),
    EnvVarSpec("AWS_MAX_ATTEMPTS", "Attempts per call, the first included.", secret=False),
    EnvVarSpec(
        "AWS_DEFAULTS_MODE",
        "Timeouts and retries preset (legacy, standard, in-region, cross-region, mobile, auto).", secret=False,
    ),
    EnvVarSpec(
        "AWS_CA_BUNDLE",
        "Certificate bundle for AWS calls (default certifi's).", secret=False,
    ),
    EnvVarSpec(
        "AWS_REQUEST_CHECKSUM_CALCULATION",
        "when_supported (default) or when_required: checksum of S3 uploads.", secret=False,
    ),
)


# Read by the `kirak` command itself (login, deploy), never by an app: kept out of
# env_requirements, `kirak env` and `kirak env push`.
CLI_ENV_VARS = (
    EnvVarSpec(
        "KIRAK_API_KEY",
        "Deploy service API key for `kirak deploy`, `kirak logs` and `kirak env push`, in place of "
        "`kirak login` (CI). Used before the stored login token.",
    ),
    EnvVarSpec(
        "KIRAK_STUDIO_URL",
        "Address of the deploy service that `kirak login`, `kirak deploy`, `kirak logs` and `kirak env push` talk to.",
        secret=False,
        default="https://studio.kirak.io",
    ),
    EnvVarSpec(
        "KIRAK_SKIP_VERSION_CHECK",
        "Any value hides the CLI's routine notice of a newer Kirak release (a security notice is "
        "always shown) and skips `kirak deploy`'s check of the Kirak version Studio deploys.",
        secret=False,
    ),
    EnvVarSpec(
        "PORT",
        "Local port `kirak run` serves the project on when `--port` is not given.",
        secret=False,
        default="8000",
    ),
    EnvVarSpec(
        "KIRAK_NO_INPUT",
        "A true value (1, true, yes, on) makes `kirak deploy` ask nothing, as `--no-input` does: "
        "a choice it needs stops with the options instead (scripts, CI, agents).",
        secret=False,
    ),
    EnvVarSpec(
        "CI",
        "Set to a true value by most CI services; `kirak deploy` then asks nothing, as with `--no-input`.",
        secret=False,
    ),
    EnvVarSpec(
        "SSH_CONNECTION",
        "Set by SSH on the remote machine; `kirak login` then opens no browser and prints the URL only.",
        secret=False,
    ),
    EnvVarSpec(
        "SSH_TTY",
        "Set by SSH on the remote machine; `kirak login` then opens no browser and prints the URL only.",
        secret=False,
    ),
    EnvVarSpec(
        "DISPLAY",
        "Linux: the X display; without it or WAYLAND_DISPLAY, `kirak login` opens no browser and prints the "
        "URL only.",
        secret=False,
    ),
    EnvVarSpec(
        "WAYLAND_DISPLAY",
        "Linux: the Wayland display; without it or DISPLAY, `kirak login` opens no browser and prints the "
        "URL only.",
        secret=False,
    ),
    EnvVarSpec(
        "NO_COLOR",
        "Any non-empty value turns colour off in the CLI's text output, also on a terminal.",
        secret=False,
    ),
    EnvVarSpec(
        "FORCE_COLOR",
        "Any non-empty value colours the CLI's text output when the stream is not a terminal (a CI log); "
        "NO_COLOR wins.",
        secret=False,
    ),
    EnvVarSpec(
        "APPDATA",
        "Windows only: the folder the CLI stores its login token and version check in "
        "(set by Windows; elsewhere the home folder).",
        secret=False,
    ),
)
