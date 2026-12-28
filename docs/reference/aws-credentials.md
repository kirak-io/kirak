# AWS Credentials

The AWS providers - Storage `aws` (Amazon S3), Notifications `aws_ses` and `aws_sns`, and Vector
`s3_vectors` - call AWS through Kirak's own AWS client. It needs no AWS package: `pip install
kirak[storage]`, `kirak[notifications-ses]`, `kirak[notifications-sns]` and
`kirak[vector-s3vectors]` install no boto3.

When a provider has its keys in Kirak (`KIRAK_STORAGE_<INSTANCE>_ACCESS_KEY` and `_SECRET_KEY`,
and the same for the other modules), those keys are used and nothing below applies. When it has
none, the keys are looked up the way the AWS SDKs look them up: the AWS default credential chain,
with the same files, variables and order as boto3. A server on EC2, ECS, EKS or Lambda, a
developer machine with `aws configure` or `aws sso login`, and a CI job with an assumed role all
work without keys in Kirak.

The S3-compatible providers (Wasabi, Cloudflare R2, DigitalOcean Spaces, Cubbit, OVHcloud,
Backblaze B2) always need their keys in Kirak; they do not use the chain.

## Where the Keys Come From

The first source that has keys wins, in this order:

| # | Source | What it reads |
|---|--------|---------------|
| 1 | Environment | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` |
| 2 | Assume role | a profile with `role_arn` and `source_profile` or `credential_source`; with `mfa_serial` the code is asked for once at the terminal and the keys cannot be renewed |
| 3 | Web identity | `AWS_WEB_IDENTITY_TOKEN_FILE` and `AWS_ROLE_ARN`, or the profile's `web_identity_token_file` (EKS IRSA) |
| 4 | IAM Identity Center (SSO) | a profile with `sso_session` or `sso_start_url`, after `aws sso login` |
| 5 | Credentials file | `~/.aws/credentials`, the profile's section |
| 6 | `aws login` | refused: it needs `botocore[crt]`, which Kirak never installed |
| 7 | `credential_process` | the profile's command, run without a shell |
| 8 | Config file | `~/.aws/config`, keys in the profile's section |
| 9 | EC2 credentials file | the file `AWS_CREDENTIAL_FILE` names |
| 10 | boto2 config | the file `BOTO_CONFIG` names, or `/etc/boto.cfg` and `~/.boto` |
| 11 | Container | the ECS or EKS Pod Identity endpoint (`AWS_CONTAINER_CREDENTIALS_RELATIVE_URI` or `_FULL_URI`) |
| 12 | Instance metadata | the EC2 instance's role (IMDSv2, then v1 unless disabled) |

The profile is `AWS_DEFAULT_PROFILE`, else `AWS_PROFILE`, else `default`; a named profile that does
not exist stops the app at startup. The lookup runs once per process, at the first AWS call.
Temporary keys are renewed before they expire (from 15 minutes before; a call waits for them from
10 minutes before).

On Cloudflare Workers only the environment source is used: a Worker has no files, processes or
instance metadata, so set the provider's keys in Kirak.

When no source has keys, the provider's `check()` reports `credentials_missing` ("No access key set, and the
AWS default credential chain found none") and an operation fails as unavailable (502).

## Other AWS Settings

These also come from the environment and the profile, as for boto3: the endpoint
(`AWS_ENDPOINT_URL_<SERVICE>`, the profile's `services` section, `AWS_ENDPOINT_URL`,
`endpoint_url`), FIPS and dual-stack endpoints, retries (`retry_mode`, `max_attempts`; a provider's
own `max_retries` wins), the defaults mode, the certificate bundle (`AWS_CA_BUNDLE` or `ca_bundle`,
else certifi's), the profile's `s3` section, and S3 upload checksums. Proxies come from
`HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` or the system's proxy settings. The region of each call
is the provider's own region from `kirak.json`; `AWS_REGION` is used only by the chain's own calls
(STS, SSO).

## Environment Variables

These are AWS's variables, not Kirak settings: `kirak env` does not list them and `kirak env push`
does not send them. Secret ones are marked.

| Variable | Secret | Purpose |
|----------|--------|---------|
| `AWS_ACCESS_KEY_ID` | yes | Access key ID of the environment source. |
| `AWS_SECRET_ACCESS_KEY` | yes | Secret access key of the environment source. |
| `AWS_SESSION_TOKEN` | yes | Session token of temporary keys in the environment. |
| `AWS_SECURITY_TOKEN` | yes | Session token too; wins over AWS_SESSION_TOKEN when both are set. |
| `AWS_CREDENTIAL_EXPIRATION` |  | ISO 8601 expiry of the keys in the environment. |
| `AWS_ACCOUNT_ID` |  | Account ID of the keys in the environment. |
| `AWS_PROFILE` |  | Profile to use from the config files. |
| `AWS_DEFAULT_PROFILE` |  | Profile to use; wins over AWS_PROFILE. |
| `AWS_CONFIG_FILE` |  | Path of the config file (default ~/.aws/config). |
| `AWS_SHARED_CREDENTIALS_FILE` |  | Path of the credentials file (default ~/.aws/credentials). |
| `AWS_CREDENTIAL_FILE` |  | Path of an EC2-style credentials file. |
| `BOTO_CONFIG` |  | Path of a boto2 config file, still read by the credential chain. |
| `AWS_ROLE_ARN` |  | Role to assume with a web identity token. |
| `AWS_ROLE_SESSION_NAME` |  | Session name of that role. |
| `AWS_WEB_IDENTITY_TOKEN_FILE` |  | File holding the web identity token (EKS IRSA). |
| `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI` |  | Path of the ECS container credential endpoint (set by ECS). |
| `AWS_CONTAINER_CREDENTIALS_FULL_URI` |  | URL of a container credential endpoint (EKS Pod Identity). |
| `AWS_CONTAINER_AUTHORIZATION_TOKEN` | yes | Token for that endpoint. |
| `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE` |  | File holding that token. |
| `AWS_EC2_METADATA_DISABLED` |  | "true" skips EC2 instance metadata. |
| `AWS_EC2_METADATA_SERVICE_ENDPOINT` |  | Instance metadata address. |
| `AWS_EC2_METADATA_SERVICE_ENDPOINT_MODE` |  | IPv4 or IPv6 instance metadata address. |
| `AWS_EC2_METADATA_V1_DISABLED` |  | "true" refuses instance metadata without a session token. |
| `AWS_IMDS_USE_IPV6` |  | Older form of the IPv6 metadata address setting. |
| `AWS_METADATA_SERVICE_TIMEOUT` |  | Seconds to wait for instance or container metadata (default 1). |
| `AWS_METADATA_SERVICE_NUM_ATTEMPTS` |  | Tries of instance or container metadata (default 1). |
| `AWS_REGION` |  | Region for calls besides the provider's own (STS, SSO). |
| `AWS_DEFAULT_REGION` |  | Region, when AWS_REGION is not set. |
| `AWS_EXECUTION_ENV` |  | Set by AWS Lambda and ECS; names the runtime. |
| `AWS_ENDPOINT_URL` |  | Endpoint for every AWS service. |
| `AWS_ENDPOINT_URL_<SERVICE>` |  | Endpoint for one service (AWS_ENDPOINT_URL_S3, _SES, _SNS, _S3VECTORS, _STS). |
| `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS` |  | "true" ignores the endpoint variables and settings. |
| `AWS_USE_FIPS_ENDPOINT` |  | "true" uses FIPS endpoints. |
| `AWS_USE_DUALSTACK_ENDPOINT` |  | "true" uses dual-stack (IPv6) endpoints. |
| `AWS_STS_REGIONAL_ENDPOINTS` |  | "legacy" or "regional" STS endpoint (default regional). |
| `AWS_S3_US_EAST_1_REGIONAL_ENDPOINT` |  | "regional" uses s3.us-east-1.amazonaws.com in us-east-1. |
| `AWS_S3_USE_ARN_REGION` |  | "true" signs for the region in an access point ARN. |
| `AWS_S3_DISABLE_MULTIREGION_ACCESS_POINTS` |  | "true" refuses multi-region access points. |
| `AWS_S3_DISABLE_EXPRESS_SESSION_AUTH` |  | "true" signs directory buckets for s3express. |
| `AWS_RETRY_MODE` |  | standard (default), legacy or adaptive. |
| `AWS_MAX_ATTEMPTS` |  | Attempts per call, the first included. |
| `AWS_DEFAULTS_MODE` |  | Timeouts and retries preset (legacy, standard, in-region, cross-region, mobile, auto). |
| `AWS_CA_BUNDLE` |  | Certificate bundle for AWS calls (default certifi's). |
| `AWS_REQUEST_CHECKSUM_CALCULATION` |  | when_supported (default) or when_required: checksum of S3 uploads. |
