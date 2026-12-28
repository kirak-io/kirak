# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The AWS settings and the key lookup boto3 / botocore 1.44.18 did for Kirak.
Private to Core: not an app API.

    config      ~/.aws/config and ~/.aws/credentials as botocore reads them (configloader.py),
                loaded once per process like boto3's default session
    settings    the AWS_* variables and profile settings that change what is sent to S3, SES,
                SNS and S3 Vectors (configprovider.py): endpoint URLs, FIPS, dual-stack, retries,
                defaults mode, CA bundle, the s3 section, checksums
    chain       botocore's default credential chain (credentials.py:84), its 12 sources in its
                order, with temporary keys refreshed 15 min (advisory) and 10 min (mandatory)
                before they expire

Error class names and texts are botocore's: check() reports "The check raised <ClassName>".
"""
from __future__ import annotations

import asyncio
import configparser
import contextlib
import copy
import getpass
import hashlib
import ipaddress
import json
import math
import os
import random
import shlex
import subprocess  # noqa: S404 - credential_process, as botocore runs it (no shell)
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from kirak.core import aws
from kirak.core import http as kirak_http

ADVISORY_REFRESH_SECONDS = 15 * 60  # credentials.py:81
MANDATORY_REFRESH_SECONDS = 10 * 60  # credentials.py:80
ASSUME_ROLE_EXPIRY_WINDOW_SECONDS = 15 * 60
SSO_TOKEN_REFRESH_WINDOW_SECONDS = 15 * 60
STS_VERSION = "2011-06-15"
IMDS_BASE_URL = "http://169.254.169.254/"
IMDS_BASE_URL_IPV6 = "http://[fd00:ec2::254]/"
IMDS_TOKEN_PATH = "latest/api/token"
IMDS_TOKEN_TTL = "21600"
IMDS_ROLE_PATH = "latest/meta-data/iam/security-credentials/"
IMDS_ENDPOINT_MODES = ("ipv4", "ipv6")
CONTAINER_HOST = "169.254.170.2"
CONTAINER_ALLOWED_HOSTS = [CONTAINER_HOST, "169.254.170.23", "fd00:ec2::23", "localhost"]
CONTAINER_TIMEOUT_SECONDS = 2
CONTAINER_ATTEMPTS = 3
CONTAINER_SLEEP_SECONDS = 1
BOTO_CONFIG_FILES = ["/etc/boto.cfg", "~/.boto"]
# sdk-default-configuration.json: connect timeouts of the defaults modes (SES and SNS only).
DEFAULTS_MODE_CONNECT_TIMEOUT = {"standard": 3.1, "in-region": 1.1, "cross-region": 3.1, "mobile": 30.0}
# endpoints.json: the regions whose STS host is the global one with sts_regional_endpoints=legacy.
STS_LEGACY_GLOBAL_REGIONS = frozenset({
    "ap-northeast-1", "ap-south-1", "ap-southeast-1", "ap-southeast-2", "aws-global", "ca-central-1",
    "eu-central-1", "eu-north-1", "eu-west-1", "eu-west-2", "eu-west-3", "sa-east-1", "us-east-1",
    "us-east-2", "us-west-1", "us-west-2"})
SERVICE_IDS = {"s3": "S3", "ses": "SES", "sns": "SNS", "s3vectors": "S3Vectors", "sts": "STS", "sso": "SSO",
               "sso-oidc": "SSO OIDC"}

# Indirections for tests.
_sleep = asyncio.sleep


# --------------------------------------------------------------------------------------------
# Errors (botocore exceptions.py)
# --------------------------------------------------------------------------------------------

class PartialCredentialsError(aws.AwsError):
    fmt = "Partial credentials found in {provider}, missing: {cred_var}"


class CredentialRetrievalError(aws.AwsError):
    fmt = "Error when retrieving credentials from {provider}: {error_msg}"


class ProfileNotFound(aws.AwsError):
    fmt = "The config profile ({profile}) could not be found"


class ConfigNotFound(aws.AwsError):
    fmt = "The specified config file ({path}) could not be found."


class ConfigParseError(aws.AwsError):
    fmt = "Unable to parse config file: {path}"


class InvalidConfigError(aws.AwsError):
    fmt = "{error_msg}"


class InfiniteLoopConfigError(InvalidConfigError):
    fmt = ("Infinite loop in credential configuration detected. Attempting to load from profile "
           "{source_profile} which has already been visited. Visited profiles: {visited_profiles}")


class UnknownCredentialError(aws.AwsError):
    fmt = "Credential named {name} not found."


class RefreshWithMFAUnsupportedError(aws.AwsError):
    fmt = "Cannot refresh credentials: MFA token required."


class MetadataRetrievalError(aws.AwsError):
    fmt = "Error retrieving metadata: {error_msg}"


class InvalidIMDSEndpointError(aws.AwsError):
    fmt = "Invalid endpoint EC2 Instance Metadata endpoint: {endpoint}"


class InvalidIMDSEndpointModeError(aws.AwsError):
    fmt = ("Invalid EC2 Instance Metadata endpoint mode: {mode} Valid endpoint modes (case-insensitive): "
           "{valid_modes}.")


class SSOError(aws.AwsError):
    fmt = "An unspecified error happened when resolving AWS credentials or an access token from SSO."


class SSOTokenLoadError(SSOError):
    fmt = "Error loading SSO Token: {error_msg}"


class UnauthorizedSSOTokenError(SSOError):
    fmt = ("The SSO session associated with this profile has expired or is otherwise invalid. To refresh "
           "this SSO session run aws sso login with the corresponding profile.")


class _RetriesExceeded(Exception):
    """utils.py _RetriesExceededError: IMDS gave nothing usable; the source finds no keys."""


class _BadIMDSRequest(Exception):
    pass


# --------------------------------------------------------------------------------------------
# Config files (configloader.py) and the per-process view of them (session.py full_config)
# --------------------------------------------------------------------------------------------

def _expand(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(path))


def raw_config_parse(path: Optional[str], parse_subsections: bool = True) -> Dict[str, Dict[str, Any]]:
    config: Dict[str, Dict[str, Any]] = {}
    if path is None:
        return config
    path = _expand(path)
    if not os.path.isfile(path):
        raise ConfigNotFound(path=path)
    parser = configparser.RawConfigParser()
    try:
        parser.read([path])
    except (configparser.Error, UnicodeDecodeError) as e:
        raise ConfigParseError(path=path, error=e) from None
    for section in parser.sections():
        config[section] = {}
        for option in parser.options(section):
            value: Any = parser.get(section, option)
            if parse_subsections and value.startswith("\n"):
                try:
                    value = _parse_nested(value)
                except ValueError as e:
                    raise ConfigParseError(path=path, error=e) from None
            config[section][option] = value
    return config


def _parse_nested(value: str) -> Dict[str, str]:
    parsed = {}
    for line in value.splitlines():
        line = line.strip()
        if not line:
            continue
        key, val = line.split("=", 1)
        parsed[key.strip()] = val.strip()
    return parsed


def _parse_section(key: str, values: Dict[str, Any]) -> Dict[str, Any]:
    try:
        parts = shlex.split(key)
    except ValueError:
        return {}
    return {parts[1]: values} if len(parts) == 2 else {}


def build_profile_map(parsed: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    parsed = copy.deepcopy(parsed)
    profiles: Dict[str, Any] = {}
    sso_sessions: Dict[str, Any] = {}
    services: Dict[str, Any] = {}
    final: Dict[str, Any] = {}
    for key, values in parsed.items():
        if key.startswith("profile"):
            profiles.update(_parse_section(key, values))
        elif key.startswith("sso-session"):
            sso_sessions.update(_parse_section(key, values))
        elif key.startswith("services"):
            services.update(_parse_section(key, values))
        elif key == "default":
            profiles[key] = values
        else:
            final[key] = values
    final["profiles"] = profiles
    final["sso_sessions"] = sso_sessions
    final["services"] = services
    return final


def _environ() -> Dict[str, str]:
    return dict(os.environ)


class AwsConfig:
    """One process's view of the AWS settings, read once as boto3's default session read them."""

    def __init__(self, environ: Optional[Dict[str, str]] = None):
        self.environ = _environ() if environ is None else environ
        self.of_process = environ is None
        self.config_file = self.environ.get("AWS_CONFIG_FILE", "~/.aws/config")
        self.credentials_file = self.environ.get("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials")
        self.profile_name: Optional[str] = self.environ.get("AWS_DEFAULT_PROFILE") or self.environ.get("AWS_PROFILE")
        self._full: Optional[Dict[str, Any]] = None

    @property
    def full_config(self) -> Dict[str, Any]:
        if self._full is None:
            if kirak_http.ON_WORKERS:
                self._full = {"profiles": {}}  # a Worker has no ~/.aws
                return self._full
            try:
                self._full = build_profile_map(raw_config_parse(self.config_file))
            except ConfigNotFound:
                self._full = {"profiles": {}}
            try:
                for name, values in raw_config_parse(self.credentials_file).items():
                    self._full["profiles"].setdefault(name, {}).update(values)
            except ConfigNotFound:
                pass
        return self._full

    def scoped(self) -> Dict[str, Any]:
        """session.get_scoped_config: the profile's settings; a named profile must exist."""
        profiles = self.full_config["profiles"]
        if self.profile_name is None:
            return profiles.get("default", {})
        if self.profile_name not in profiles:
            raise ProfileNotFound(profile=self.profile_name)
        return profiles[self.profile_name]

    def variable(self, config_key: Optional[str], env_names, default=None, convert=None):
        """configprovider.py: the environment first, then the profile, then the default."""
        names = [env_names] if isinstance(env_names, str) else list(env_names or [])
        for name in names:
            if name in self.environ:
                value = self.environ[name]
                return convert(value) if convert else value
        if config_key is not None:
            scoped = self.scoped()
            if config_key in scoped:
                value = scoped[config_key]
                return convert(value) if convert else value
        return default


def ensure_boolean(value) -> bool:
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.lower() == "true"


_config: Optional[AwsConfig] = None


def config() -> AwsConfig:
    global _config
    if _config is None:
        _config = AwsConfig()
    return _config


def reset() -> None:
    """Forget the settings and keys found (tests; boto3's DEFAULT_SESSION = None)."""
    global _config, _resolver, _keys, _resolve_lock
    _config = None
    _resolver = None
    _keys = None
    _resolve_lock = None


# --------------------------------------------------------------------------------------------
# Settings (configprovider.py, args.py)
# --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ClientSettings:
    """Everything a client for one service takes from the environment and the profile."""

    endpoint: aws.EndpointConfig
    retry: aws.RetryPolicy
    connect_timeout: float = aws.DEFAULT_TIMEOUT_SECONDS
    read_timeout: float = aws.DEFAULT_TIMEOUT_SECONDS
    ca_bundle: Optional[str] = None
    request_checksum_calculation: str = "when_supported"
    payload_signing_enabled: Optional[bool] = None
    extra: Dict[str, Any] = field(default_factory=dict)


def _s3_section(cfg: AwsConfig) -> Dict[str, Any]:
    section = cfg.scoped().get("s3", {})
    return section if isinstance(section, dict) else {}


def _configured_endpoint_url(cfg: AwsConfig, service: str) -> Optional[str]:
    """configprovider.py ConfiguredEndpointProvider: the service's variable, the profile's services
    section, AWS_ENDPOINT_URL, the profile's endpoint_url."""
    if ensure_boolean(cfg.variable("ignore_configured_endpoint_urls", "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS")):
        return None
    service_id = SERVICE_IDS[service]
    env_name = "AWS_ENDPOINT_URL_" + service_id.replace(" ", "_").upper()
    if env_name in cfg.environ:
        return cfg.environ[env_name]
    scoped = cfg.scoped()
    services_name = scoped.get("services")
    if services_name:
        section = cfg.full_config.get("services", {}).get(services_name, {})
        service_config = section.get(service_id.replace(" ", "_").lower(), {})
        if isinstance(service_config, dict) and "endpoint_url" in service_config:
            return service_config["endpoint_url"]
    if "AWS_ENDPOINT_URL" in cfg.environ:
        return cfg.environ["AWS_ENDPOINT_URL"]
    return scoped.get("endpoint_url")


def _defaults_mode(cfg: AwsConfig, region: str) -> str:
    mode = (cfg.variable("defaults_mode", "AWS_DEFAULTS_MODE", "legacy") or "legacy").lower()
    if mode != "auto":
        return mode
    # configprovider.py:594 _resolve_auto_mode: the execution environment's region (the IMDS
    # region lookup botocore adds is not repeated here: Kirak never sets AWS_DEFAULTS_MODE=auto).
    if cfg.environ.get("AWS_EXECUTION_ENV"):
        current = cfg.environ.get("AWS_REGION") or cfg.environ.get("AWS_DEFAULT_REGION")
        if current:
            return "in-region" if current == region else "cross-region"
    return "standard"


def client_settings(service: str, region: str, *, endpoint_url: Optional[str] = None,
                    retry: Optional[aws.RetryPolicy] = None, explicit_timeouts: bool = False) -> ClientSettings:
    """The settings boto3.client(service, region_name=region, endpoint_url=...) would have used.
    retry: a module's own Config(retries=...), which wins over the environment. explicit_timeouts:
    the module passes a Config, so the defaults mode does not change the connect timeout (S3, S3
    Vectors)."""
    cfg = config()
    cfg.scoped()  # a named profile that does not exist fails here, as at boto3.client()
    mode = _defaults_mode(cfg, region)
    s3 = _s3_section(cfg) if service == "s3" else {}
    configured = endpoint_url or _configured_endpoint_url(cfg, service)
    us_east_1 = cfg.variable(None, "AWS_S3_US_EAST_1_REGIONAL_ENDPOINT") or s3.get("us_east_1_regional_endpoint")
    if us_east_1 is None and mode != "legacy":
        us_east_1 = "regional"
    use_arn_region = cfg.variable("s3_use_arn_region", "AWS_S3_USE_ARN_REGION")
    if use_arn_region is None:
        use_arn_region = s3.get("use_arn_region", True)
    disable_mrap = cfg.variable("s3_disable_multiregion_access_points", "AWS_S3_DISABLE_MULTIREGION_ACCESS_POINTS")
    if disable_mrap is None:
        disable_mrap = s3.get("s3_disable_multiregion_access_points", False)
    endpoint = aws.EndpointConfig(
        endpoint_url=configured,
        use_fips=ensure_boolean(cfg.variable("use_fips_endpoint", "AWS_USE_FIPS_ENDPOINT", False)),
        use_dualstack=ensure_boolean(cfg.variable("use_dualstack_endpoint", "AWS_USE_DUALSTACK_ENDPOINT", False))
        or ensure_boolean(s3.get("use_dualstack_endpoint", False)),
        addressing_style=s3.get("addressing_style", "auto"),
        use_accelerate=ensure_boolean(s3.get("use_accelerate_endpoint", False)),
        us_east_1_regional=us_east_1 == "regional",
        use_arn_region=ensure_boolean(use_arn_region),
        s3_disable_express_session_auth=ensure_boolean(
            cfg.variable("s3_disable_express_session_auth", "AWS_S3_DISABLE_EXPRESS_SESSION_AUTH", False)),
        s3_disable_multiregion_access_points=ensure_boolean(disable_mrap),
    )
    if retry is None:
        max_attempts = cfg.variable("max_attempts", "AWS_MAX_ATTEMPTS", None, int)
        retry = aws.RetryPolicy(cfg.variable("retry_mode", "AWS_RETRY_MODE", aws.STANDARD), max_attempts)
    connect = aws.DEFAULT_TIMEOUT_SECONDS
    if not explicit_timeouts and mode in DEFAULTS_MODE_CONNECT_TIMEOUT:
        connect = DEFAULTS_MODE_CONNECT_TIMEOUT[mode]
    payload_signing = s3.get("payload_signing_enabled")
    return ClientSettings(
        endpoint=endpoint, retry=retry, connect_timeout=connect, ca_bundle=cfg.variable("ca_bundle", "AWS_CA_BUNDLE"),
        request_checksum_calculation=cfg.variable("request_checksum_calculation", "AWS_REQUEST_CHECKSUM_CALCULATION",
                                                  "when_supported").lower(),
        payload_signing_enabled=None if payload_signing is None else ensure_boolean(payload_signing),
        extra={"sts_regional_endpoints": cfg.variable("sts_regional_endpoints", "AWS_STS_REGIONAL_ENDPOINTS",
                                                      "regional"), "defaults_mode": mode},
    )


def make_client(service: str, region: str, credentials: Optional[aws.CredentialSource], *,
                endpoint_url: Optional[str] = None, retry: Optional[aws.RetryPolicy] = None,
                explicit_timeouts: bool = False) -> aws.AwsClient:
    s = client_settings(service, region, endpoint_url=endpoint_url, retry=retry, explicit_timeouts=explicit_timeouts)
    endpoint = s.endpoint
    if service == "sts" and endpoint.endpoint_url is None and s.extra["sts_regional_endpoints"] == "legacy" \
            and region in STS_LEGACY_GLOBAL_REGIONS and not (endpoint.use_fips or endpoint.use_dualstack):
        endpoint = aws.EndpointConfig(endpoint_url="https://sts.amazonaws.com")
        region = "us-east-1"
    return aws.AwsClient(service, region, credentials, config=endpoint, retry=s.retry,
                         connect_timeout=s.connect_timeout, read_timeout=s.read_timeout, ca_bundle=s.ca_bundle)


# --------------------------------------------------------------------------------------------
# Credentials that refresh (credentials.py RefreshableCredentials)
# --------------------------------------------------------------------------------------------

Fetched = Dict[str, Any]  # access_key, secret_key, token, expiry_time (str or datetime), account_id
Refresher = Callable[[], Awaitable[Fetched]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value) -> datetime:
    """dateutil.parser.parse for the forms AWS and credential_process give."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = parsedate_to_datetime(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class Keys:
    """A credential source's answer: fixed keys, or keys a refresher renews before they expire."""

    def __init__(self, method: str, fetched: Optional[Fetched] = None, refresh: Optional[Refresher] = None):
        self.method = method
        self._refresh_using = refresh
        self._lock = asyncio.Lock()
        self._current: Optional[aws.Credentials] = None
        self._expiry: Optional[datetime] = None
        self.account_id: Optional[str] = None
        if fetched is not None:
            self._set(fetched)

    def _set(self, fetched: Fetched) -> None:
        self._current = aws.Credentials(fetched["access_key"], fetched["secret_key"], fetched.get("token"))
        expiry = fetched.get("expiry_time")
        self._expiry = parse_time(expiry) if expiry is not None else None
        self.account_id = fetched.get("account_id")

    def _seconds_left(self) -> Optional[float]:
        if self._expiry is None:
            return None
        return (self._expiry - _now()).total_seconds()

    def _needs_refresh(self, window: int) -> bool:
        if self._current is None:
            return True
        left = self._seconds_left()
        return left is not None and left < window

    async def __call__(self) -> Optional[aws.Credentials]:
        """The keys to sign with (credentials.py:563 _refresh)."""
        if self._refresh_using is None or not self._needs_refresh(ADVISORY_REFRESH_SECONDS):
            return self._current
        async with self._lock:
            if not self._needs_refresh(ADVISORY_REFRESH_SECONDS):
                return self._current
            mandatory = self._needs_refresh(MANDATORY_REFRESH_SECONDS)
            try:
                self._set(await self._refresh_using())
            except Exception:
                if mandatory:
                    raise
                return self._current  # advisory: keep the keys that still work
            left = self._seconds_left()
            if left is not None and left <= 0:
                raise RuntimeError("Credentials were refreshed, but the refreshed credentials are still expired.")
        return self._current



# --------------------------------------------------------------------------------------------
# The sources, in botocore's order
# --------------------------------------------------------------------------------------------

class Source:
    METHOD = ""
    CANONICAL_NAME: Optional[str] = None

    async def load(self) -> Optional[Keys]:
        raise NotImplementedError


def _static_pair(mapping: Dict[str, Any], access: str, secret: str, method: str) -> Tuple[str, str]:
    """credentials.py _extract_creds_from_mapping."""
    try:
        return mapping[access], mapping[secret]
    except KeyError as e:
        raise PartialCredentialsError(provider=method, cred_var=str(e.args[0])) from None


class EnvSource(Source):
    METHOD, CANONICAL_NAME = "env", "Environment"

    def __init__(self, environ: Dict[str, str]):
        self.environ = environ

    def _fetch(self, require_expiry: bool) -> Fetched:
        env = self.environ
        access = env.get("AWS_ACCESS_KEY_ID", "")
        if not access:
            raise PartialCredentialsError(provider=self.METHOD, cred_var="AWS_ACCESS_KEY_ID")
        secret = env.get("AWS_SECRET_ACCESS_KEY", "")
        if not secret:
            raise PartialCredentialsError(provider=self.METHOD, cred_var="AWS_SECRET_ACCESS_KEY")
        token = env.get("AWS_SECURITY_TOKEN", "") or env.get("AWS_SESSION_TOKEN", "") or None
        expiry = env.get("AWS_CREDENTIAL_EXPIRATION", "") or None
        if require_expiry and not expiry:
            raise PartialCredentialsError(provider=self.METHOD, cred_var="AWS_CREDENTIAL_EXPIRATION")
        return {"access_key": access, "secret_key": secret, "token": token, "expiry_time": expiry,
                "account_id": env.get("AWS_ACCOUNT_ID", "") or None}

    async def load(self) -> Optional[Keys]:
        if not self.environ.get("AWS_ACCESS_KEY_ID", ""):
            return None
        fetched = self._fetch(require_expiry=False)
        if fetched["expiry_time"] is None:
            return Keys(self.METHOD, fetched)

        async def refresh() -> Fetched:
            return self._fetch(require_expiry=True)

        return Keys(self.METHOD, fetched, refresh)


class _FileSource(Source):
    """Sources that read files: off the event loop, as botocore's thread did."""

    async def load(self) -> Optional[Keys]:
        if kirak_http.ON_WORKERS:
            return None
        fetched = await asyncio.to_thread(self.read)
        return None if fetched is None else Keys(self.METHOD, fetched)

    def read(self) -> Optional[Fetched]:
        raise NotImplementedError


class SharedCredentialsSource(_FileSource):
    METHOD, CANONICAL_NAME = "shared-credentials-file", "SharedCredentials"

    def __init__(self, path: str, profile: str):
        self.path, self.profile = path, profile

    def read(self) -> Optional[Fetched]:
        try:
            available = raw_config_parse(self.path)
        except ConfigNotFound:
            return None
        section = available.get(self.profile)
        if section is None or "aws_access_key_id" not in section:
            return None
        access, secret = _static_pair(section, "aws_access_key_id", "aws_secret_access_key", self.METHOD)
        token = section.get("aws_security_token", section.get("aws_session_token"))
        return {"access_key": access, "secret_key": secret, "token": token, "account_id": section.get("aws_account_id")}


class ConfigFileSource(_FileSource):
    METHOD, CANONICAL_NAME = "config-file", "SharedConfig"

    def __init__(self, path: str, profile: str):
        self.path, self.profile = path, profile

    def read(self) -> Optional[Fetched]:
        try:
            profiles = build_profile_map(raw_config_parse(self.path))["profiles"]
        except ConfigNotFound:
            return None
        section = profiles.get(self.profile)
        if section is None or "aws_access_key_id" not in section:
            return None
        access, secret = _static_pair(section, "aws_access_key_id", "aws_secret_access_key", self.METHOD)
        token = section.get("aws_security_token", section.get("aws_session_token"))
        return {"access_key": access, "secret_key": secret, "token": token, "account_id": section.get("aws_account_id")}


class Ec2CredentialsFileSource(_FileSource):
    METHOD, CANONICAL_NAME = "ec2-credentials-file", "Ec2Config"

    def __init__(self, environ: Dict[str, str]):
        self.environ = environ

    def read(self) -> Optional[Fetched]:
        if "AWS_CREDENTIAL_FILE" not in self.environ:
            return None
        path = os.path.expanduser(self.environ["AWS_CREDENTIAL_FILE"])
        try:
            with open(path) as f:
                contents = f.read()
        except OSError:
            raise ConfigNotFound(path=path) from None  # not caught: botocore lets it end the lookup
        values = {}
        for line in contents.splitlines():
            if "=" in line:
                key, val = line.split("=", 1)
                values[key.strip()] = val.strip()
        if "AWSAccessKeyId" not in values:
            return None
        return {"access_key": values["AWSAccessKeyId"], "secret_key": values["AWSSecretKey"]}


class BotoConfigSource(_FileSource):
    METHOD, CANONICAL_NAME = "boto-config", "Boto2Config"

    def __init__(self, environ: Dict[str, str]):
        self.environ = environ

    def read(self) -> Optional[Fetched]:
        locations = [self.environ["BOTO_CONFIG"]] if "BOTO_CONFIG" in self.environ else BOTO_CONFIG_FILES
        for path in locations:
            try:
                parsed = raw_config_parse(path)
            except ConfigNotFound:
                continue
            section = parsed.get("Credentials")
            if section and "aws_access_key_id" in section:
                access, secret = _static_pair(section, "aws_access_key_id", "aws_secret_access_key", self.METHOD)
                return {"access_key": access, "secret_key": secret}
        return None


def shell_split(command: str, platform: Optional[str] = None) -> List[str]:
    """compat.py compat_shell_split: shlex on POSIX, botocore's own splitter on Windows."""
    if (platform or sys.platform) != "win32":
        return shlex.split(command)
    if not command:
        return []
    parts: List[str] = []
    buff: List[str] = []
    quoted = False
    slashes = 0
    for ch in command:
        if ch == "\\":
            slashes += 1
        elif ch == '"':
            if slashes > 0:
                buff.append("\\" * math.floor(slashes / 2))
                remainder = slashes % 2
                slashes = 0
                if remainder == 1:
                    buff.append('"')
                    continue
            quoted = not quoted
            buff.append("")
        elif ch in (" ", "\t") and not quoted:
            if slashes > 0:
                buff.append("\\" * slashes)
                slashes = 0
            if buff:
                parts.append("".join(buff))
                buff = []
        else:
            if slashes > 0:
                buff.append("\\" * slashes)
                slashes = 0
            buff.append(ch)
    if quoted:
        raise ValueError(f"No closing quotation in string: {command}")
    if slashes > 0:
        buff.append("\\" * slashes)
    if buff:
        parts.append("".join(buff))
    return parts


class ProcessSource(Source):
    METHOD = "custom-process"

    def __init__(self, cfg: AwsConfig, profile: str):
        self.cfg, self.profile = cfg, profile

    def _profile(self) -> Dict[str, Any]:
        return self.cfg.full_config.get("profiles", {}).get(self.profile, {})

    def _run(self, command: str) -> Fetched:
        process = subprocess.Popen(shell_split(command), stdout=subprocess.PIPE,  # noqa: S603 - no shell
                                   stderr=subprocess.PIPE)
        stdout, stderr = process.communicate()
        if process.returncode != 0:
            raise CredentialRetrievalError(provider=self.METHOD, error_msg=stderr.decode("utf-8"))
        parsed = json.loads(stdout.decode("utf-8"))
        version = parsed.get("Version", "<Version key not provided>")
        if version != 1:
            raise CredentialRetrievalError(provider=self.METHOD, error_msg=(
                f"Unsupported version '{version}' for credential process provider, supported versions: 1"))
        try:
            return {"access_key": parsed["AccessKeyId"], "secret_key": parsed["SecretAccessKey"],
                    "token": parsed.get("SessionToken"), "expiry_time": parsed.get("Expiration"),
                    "account_id": parsed.get("AccountId") or self._profile().get("aws_account_id")}
        except KeyError as e:
            raise CredentialRetrievalError(provider=self.METHOD,
                                           error_msg=f"Missing required key in response: {e}") from None

    async def load(self) -> Optional[Keys]:
        if kirak_http.ON_WORKERS:
            return None
        command = self._profile().get("credential_process")
        if command is None:
            return None
        fetched = await asyncio.to_thread(self._run, command)
        if fetched.get("expiry_time") is None:
            return Keys(self.METHOD, fetched)

        async def refresh() -> Fetched:
            return await asyncio.to_thread(self._run, command)

        return Keys(self.METHOD, fetched, refresh)


class LoginSource(Source):
    """`aws login` sessions: botocore needs botocore[crt] for them, which Kirak never installed."""

    METHOD = "login"

    def __init__(self, cfg: AwsConfig, profile: str):
        self.cfg, self.profile = cfg, profile

    async def load(self) -> Optional[Keys]:
        if "login_session" not in self.cfg.full_config.get("profiles", {}).get(self.profile, {}):
            return None
        raise aws.MissingDependencyException(msg=(
            'Using the login credential provider requires an additional dependency. You will need to pip '
            'install "botocore[crt]" before proceeding.'))


# ---- STS: assume role, web identity ---------------------------------------------------------

def _sts_fetched(result) -> Fetched:
    """AssumeRole* results with the account from the role ARN (credentials.py
    _add_account_id_to_response)."""
    creds = result.find("Credentials")
    arn = result.findtext("AssumedRoleUser/Arn")
    account = arn.split(":")[4] if arn and len(arn.split(":")) > 4 else None
    return {"access_key": creds.findtext("AccessKeyId"), "secret_key": creds.findtext("SecretAccessKey"),
            "token": creds.findtext("SessionToken"), "expiry_time": creds.findtext("Expiration"),
            "account_id": account}


class _CachedFetcher:
    """credentials.py CachedCredentialFetcher: one STS answer reused until 15 min before expiry."""

    def __init__(self, cache: Dict[str, Any], key: str):
        self._cache, self._key = cache, key

    async def fetch(self) -> Fetched:
        cached = self._cache.get(self._key)
        if cached is not None and (parse_time(cached["expiry_time"]) - _now()).total_seconds() \
                >= ASSUME_ROLE_EXPIRY_WINDOW_SECONDS:
            return dict(cached)
        fetched = await self._get()
        self._cache[self._key] = dict(fetched)
        return fetched

    async def _get(self) -> Fetched:
        raise NotImplementedError


def _role_cache_key(args: Dict[str, Any], default_name: bool) -> str:
    args = dict(args)
    if default_name:
        args.pop("RoleSessionName", None)
    digest = hashlib.sha1(json.dumps(args, sort_keys=True).encode("utf-8"), usedforsecurity=False).hexdigest()  # noqa: S324
    return digest.replace(":", "_").replace(os.sep, "_").replace("/", "_")


class _AssumeRoleFetcher(_CachedFetcher):
    def __init__(self, resolver: "Resolver", source: Keys, role_arn: str, extra: Dict[str, Any]):
        self._resolver, self._source = resolver, source
        self._args = {**extra, "RoleArn": role_arn}
        default_name = not self._args.get("RoleSessionName")
        if default_name:
            self._args["RoleSessionName"] = f"botocore-session-{int(time.time())}"
        super().__init__(resolver.cache, _role_cache_key(self._args, default_name))

    async def _get(self) -> Fetched:
        args = dict(self._args)
        serial = args.get("SerialNumber")
        if serial is not None:
            args["TokenCode"] = await asyncio.to_thread(getpass.getpass, f"Enter MFA code for {serial}: ")
        _validate_sts(args)
        client = make_client("sts", self._resolver.region, self._source)
        result = await client.query("AssumeRole", STS_VERSION, list(args.items()))
        return _sts_fetched(result)


class _WebIdentityFetcher(_CachedFetcher):
    def __init__(self, resolver: "Resolver", token_file: str, role_arn: str, extra: Dict[str, Any]):
        self._resolver, self._token_file = resolver, token_file
        self._args = {**extra, "RoleArn": role_arn}
        default_name = not self._args.get("RoleSessionName")
        if default_name:
            self._args["RoleSessionName"] = f"botocore-session-{int(time.time())}"
        super().__init__(resolver.cache, _role_cache_key(self._args, default_name))

    async def _get(self) -> Fetched:
        token = await asyncio.to_thread(_read_text, self._token_file)
        _validate_sts({**self._args, "WebIdentityToken": token})
        client = make_client("sts", self._resolver.region, None)
        # retries/special.py RetryIDPCommunicationError: retried like a modeled transient error.
        result = await client.query("AssumeRoleWithWebIdentity", STS_VERSION,
                                    [*self._args.items(), ("WebIdentityToken", token)],
                                    errors={"IDPCommunicationError": False})
        return _sts_fetched(result)


# STS's minimums for what the chain sends (botocore validate.py checks them in the request's order).
_STS_MIN_LENGTH = {"RoleArn": 20, "RoleSessionName": 2, "ExternalId": 2, "SerialNumber": 9, "TokenCode": 6,
                   "WebIdentityToken": 4}
_STS_MIN_VALUE = {"DurationSeconds": 900}


def _validate_sts(args: Dict[str, Any]) -> None:
    problems = []
    for name, value in args.items():
        if name in _STS_MIN_LENGTH:
            problems.append(aws.too_short(name, value, _STS_MIN_LENGTH[name]))
        elif name in _STS_MIN_VALUE:
            problems.append(aws.too_small(name, value, _STS_MIN_VALUE[name]))
    aws.validate(*problems)


def _read_text(path: str) -> str:
    with open(path) as f:
        return f.read()


class WebIdentitySource(Source):
    METHOD = "assume-role-with-web-identity"
    _ENV = {"web_identity_token_file": "AWS_WEB_IDENTITY_TOKEN_FILE", "role_session_name": "AWS_ROLE_SESSION_NAME",
            "role_arn": "AWS_ROLE_ARN"}

    def __init__(self, resolver: "Resolver", profile: str, disable_env: bool):
        self.resolver, self.profile, self.disable_env = resolver, profile, disable_env

    def _get(self, key: str) -> Optional[str]:
        env_key = self._ENV[key]
        if not self.disable_env and env_key in self.resolver.cfg.environ:
            return self.resolver.cfg.environ[env_key]
        return self.resolver.cfg.full_config.get("profiles", {}).get(self.profile, {}).get(key)

    async def load(self) -> Optional[Keys]:
        token_file = self._get("web_identity_token_file")
        if not token_file:
            return None
        role_arn = self._get("role_arn")
        if not role_arn:
            raise InvalidConfigError(error_msg=(
                "The provided profile or the current environment is configured to assume role with web identity "
                "but has no role ARN configured. Ensure that the profile has the role_arnconfiguration set or "
                "the AWS_ROLE_ARN env var is set."))
        extra = {}
        session_name = self._get("role_session_name")
        if session_name is not None:
            extra["RoleSessionName"] = session_name
        fetcher = _WebIdentityFetcher(self.resolver, token_file, role_arn, extra)
        return Keys(self.METHOD, refresh=fetcher.fetch)  # deferred: STS is called at the first signing


class AssumeRoleSource(Source):
    METHOD = "assume-role"

    def __init__(self, resolver: "Resolver", profile: str):
        self.resolver, self.profile = resolver, profile
        self._visited = [profile]

    def _profiles(self) -> Dict[str, Any]:
        return self.resolver.cfg.full_config.get("profiles", {})

    @staticmethod
    def _has_role(profile: Dict[str, Any]) -> bool:
        return "role_arn" in profile and "web_identity_token_file" not in profile

    @staticmethod
    def _has_static(profile: Dict[str, Any]) -> bool:
        return "aws_secret_access_key" in profile or "aws_access_key_id" in profile

    async def load(self) -> Optional[Keys]:
        if self._has_role(self._profiles().get(self.profile, {})):
            return await self._assume(self.profile)
        return None

    async def _assume(self, name: str) -> Keys:
        profile = self._profiles()[name]
        source_profile, credential_source = profile.get("source_profile"), profile.get("credential_source")
        if credential_source is not None and source_profile is not None:
            raise InvalidConfigError(error_msg=f'The profile "{name}" contains both source_profile and '
                                               'credential_source.')
        if credential_source is None and source_profile is None:
            raise PartialCredentialsError(provider=self.METHOD, cred_var="source_profile or credential_source")
        if credential_source is not None:
            if not self.resolver.is_named_source(credential_source):
                raise InvalidConfigError(error_msg=f'The credential source "{credential_source}" referenced in '
                                                   f'profile "{name}" is not valid.')
        else:
            self._check_source_profile(name, source_profile)
        extra: Dict[str, Any] = {}
        for key, arg in (("role_session_name", "RoleSessionName"), ("external_id", "ExternalId"),
                         ("mfa_serial", "SerialNumber")):
            if profile.get(key) is not None:
                extra[arg] = profile[key]
        if profile.get("duration_seconds") is not None:
            with contextlib.suppress(ValueError):  # botocore drops a value that is not a number
                extra["DurationSeconds"] = int(profile["duration_seconds"])
        if credential_source is not None:
            source = await self.resolver.named_source(credential_source)
            if source is None:
                raise CredentialRetrievalError(provider=credential_source, error_msg=(
                    f"No credentials found in credential_source referenced in profile {name}"))
        else:
            self._visited.append(source_profile)
            source = await self._from_profile(source_profile)
        fetcher = _AssumeRoleFetcher(self.resolver, source, profile["role_arn"], extra)
        refresh = fetcher.fetch
        if extra.get("SerialNumber") is not None:
            refresh = _once(refresh)
        return Keys(self.METHOD, refresh=refresh)

    def _check_source_profile(self, parent: str, name: str) -> None:
        profiles = self._profiles()
        if name not in profiles:
            raise InvalidConfigError(error_msg=f'The source_profile "{name}" referenced in the profile "{parent}" '
                                               'does not exist.')
        if name not in self._visited:
            return
        if name != parent or not self._has_static(profiles[name]):
            raise InfiniteLoopConfigError(source_profile=name, visited_profiles=self._visited)

    async def _from_profile(self, name: str) -> Keys:
        profile = self._profiles()[name]
        if self._has_static(profile) or not self._has_role(profile):
            keys = await _first(self.resolver.profile_sources(name, disable_env=True))
            if keys is None:
                raise InvalidConfigError(error_msg=f'The source profile "{name}" must have credentials.')
            return keys
        return await self._assume(name)


def _once(refresh: Refresher) -> Refresher:
    """credentials.py create_mfa_serial_refresher: an MFA code is asked for once only."""
    called = False

    async def wrapper() -> Fetched:
        nonlocal called
        if called:
            raise RefreshWithMFAUnsupportedError()
        called = True
        return await refresh()

    return wrapper


# ---- SSO ------------------------------------------------------------------------------------

def _sso_cache_dir() -> str:
    return os.path.expanduser(os.path.join("~", ".aws", "sso", "cache"))


def _sso_cache_path(name: str) -> str:
    return os.path.join(_sso_cache_dir(), hashlib.sha1(name.encode("utf-8"), usedforsecurity=False).hexdigest() + ".json")  # noqa: S324


def _load_sso_token(start_url: str, session_name: Optional[str]) -> Dict[str, Any]:
    """utils.py SSOTokenLoader over the JSONFileCache of ~/.aws/sso/cache."""
    name = session_name if session_name is not None else start_url
    try:
        with open(_sso_cache_path(name)) as f:
            token = json.load(f)
    except (OSError, ValueError):
        raise SSOTokenLoadError(error_msg=f"Token for {name} does not exist") from None
    if "accessToken" not in token or "expiresAt" not in token:
        raise SSOTokenLoadError(error_msg=f"Token for {start_url} is invalid")
    return token


def _save_sso_token(name: str, token: Dict[str, Any]) -> None:
    os.makedirs(_sso_cache_dir(), exist_ok=True)
    path = _sso_cache_path(name)
    temp = path + ".tmp"
    with open(temp, "w") as f:
        json.dump(token, f, default=lambda v: v.strftime("%Y-%m-%dT%H:%M:%SZ"))
    os.replace(temp, path)


class SSOSource(Source):
    METHOD = "sso"
    _PROFILE_VARS = ("sso_role_name", "sso_account_id")
    _SSO_VARS = ("sso_start_url", "sso_region")

    def __init__(self, resolver: "Resolver", profile: str):
        self.resolver, self.profile = resolver, profile

    def _config(self) -> Optional[Dict[str, Any]]:
        full = self.resolver.cfg.full_config
        profile = full.get("profiles", {}).get(self.profile, {})
        if all(var not in profile for var in self._PROFILE_VARS):
            return None
        resolved, extra = dict(profile), ()
        session_name = profile.get("sso_session")
        if session_name is not None:
            sessions = full.get("sso_sessions", {})
            if session_name not in sessions:
                raise InvalidConfigError(error_msg=f'The specified sso-session does not exist: "{session_name}"')
            for key, val in sessions[session_name].items():
                if resolved.get(key, val) != val:
                    raise InvalidConfigError(error_msg=(f"The value for {key} is inconsistent between profile "
                                                        f"({resolved[key]}) and sso-session ({val})."))
                resolved[key] = val
            extra = ("sso_session",)
        missing = [v for v in (*self._PROFILE_VARS, *self._SSO_VARS, *extra) if v not in resolved]
        if missing:
            raise InvalidConfigError(error_msg=(f'The profile "{self.profile}" is configured to use SSO but is '
                                                f"missing required configuration: {', '.join(missing)}"))
        return resolved

    async def load(self) -> Optional[Keys]:
        if kirak_http.ON_WORKERS:
            return None
        sso = self._config()
        if not sso:
            return None
        args = {"roleName": sso["sso_role_name"], "accountId": sso["sso_account_id"]}
        if "sso_session" in sso:
            args["sessionName"] = sso["sso_session"]
        else:
            args["startUrl"] = sso["sso_start_url"]
        name = json.dumps(args, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha1(name.encode("utf-8"), usedforsecurity=False).hexdigest()  # noqa: S324
        fetcher = _SSOFetcher(self.resolver.cache, key, sso)
        return Keys(self.METHOD, refresh=fetcher.fetch)


class _SSOFetcher(_CachedFetcher):
    def __init__(self, cache: Dict[str, Any], key: str, sso: Dict[str, Any]):
        super().__init__(cache, key)
        self._sso = sso

    async def _token(self) -> str:
        sso, session = self._sso, self._sso.get("sso_session")
        if session is None:
            token = await asyncio.to_thread(_load_sso_token, sso["sso_start_url"], None)
            if (parse_time(token["expiresAt"]) - _now()).total_seconds() <= 0:
                raise UnauthorizedSSOTokenError()
            return token["accessToken"]
        token = await asyncio.to_thread(_load_sso_token, sso["sso_start_url"], session)
        if (parse_time(token["expiresAt"]) - _now()).total_seconds() < SSO_TOKEN_REFRESH_WINDOW_SECONDS:
            renewed = await self._refresh_token(token)
            if renewed is not None:
                await asyncio.to_thread(_save_sso_token, session, renewed)
                token = renewed
        return token["accessToken"]

    async def _refresh_token(self, token: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """tokens.py SSOTokenProvider._refresh_access_token: a refresh_token grant to SSO OIDC."""
        if any(k not in token for k in ("refreshToken", "clientId", "clientSecret", "registrationExpiresAt")):
            return None
        if (parse_time(token["registrationExpiresAt"]) - _now()).total_seconds() <= 0:
            return None
        client = make_client("sso-oidc", self._sso["sso_region"], None)
        try:
            answer = await client.rest_json("CreateToken", "/token", {
                "clientId": token["clientId"], "clientSecret": token["clientSecret"],
                "grantType": "refresh_token", "refreshToken": token["refreshToken"]})
        except aws.ClientError:
            return None
        renewed = {"startUrl": self._sso["sso_start_url"], "region": self._sso["sso_region"],
                   "accessToken": answer["accessToken"], "expiresAt": _now() + timedelta(seconds=answer["expiresIn"]),
                   "clientId": token["clientId"], "clientSecret": token["clientSecret"],
                   "registrationExpiresAt": token["registrationExpiresAt"]}
        if "refreshToken" in answer:
            renewed["refreshToken"] = answer["refreshToken"]
        return renewed

    async def _get(self) -> Fetched:
        access_token = await self._token()
        client = make_client("sso", self._sso["sso_region"], None)
        try:
            answer = await client.rest_json(
                "GetRoleCredentials", "/federation/credentials", None, method="GET",
                query=[("role_name", self._sso["sso_role_name"]), ("account_id", self._sso["sso_account_id"])],
                headers={"x-amz-sso_bearer_token": access_token})
        except aws.ClientError as e:
            if e.response.get("Error", {}).get("Code") == "UnauthorizedException":
                raise UnauthorizedSSOTokenError() from None
            raise
        role = answer["roleCredentials"]
        expiry = datetime.fromtimestamp(role["expiration"] / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"access_key": role["accessKeyId"], "secret_key": role["secretAccessKey"],
                "token": role["sessionToken"], "expiry_time": expiry, "account_id": self._sso["sso_account_id"]}


# ---- container and instance metadata --------------------------------------------------------

async def _get(url: str, *, method: str = "GET", headers: Optional[Dict[str, str]] = None, timeout: float,
               proxy: Optional[str] = None) -> httpx.Response:
    """One metadata request, its failures named as botocore's (aws._transport_error)."""
    transport = None if kirak_http.ON_WORKERS else httpx.AsyncHTTPTransport(proxy=proxy, trust_env=False)
    host = urlsplit(url).hostname or ""
    async with kirak_http.client(timeout=timeout, allowed_hosts=[host], transport=transport,
                                 trust_env=False) as client:
        try:
            return await client.request(method, url, headers=headers)
        except httpx.TransportError as e:
            raise aws._transport_error(e, url, proxy) from e


class ContainerSource(Source):
    METHOD, CANONICAL_NAME = "container-role", "EcsContainer"
    _RETRYABLE = (aws.ReadTimeoutError, aws.EndpointConnectionError, aws.ConnectionClosedError,
                  aws.ConnectTimeoutError)

    def __init__(self, environ: Dict[str, str]):
        self.environ = environ

    async def load(self) -> Optional[Keys]:
        env = self.environ
        if "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI" not in env and "AWS_CONTAINER_CREDENTIALS_FULL_URI" not in env:
            return None
        if "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI" in env:
            url = f"http://{CONTAINER_HOST}{env['AWS_CONTAINER_CREDENTIALS_RELATIVE_URI']}"
        else:
            url = env["AWS_CONTAINER_CREDENTIALS_FULL_URI"]
        fetched = await self._fetch(url)
        return Keys(self.METHOD, fetched, lambda: self._fetch(url))

    def _headers(self) -> Dict[str, str]:
        token = None
        if "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE" in self.environ:
            token = _read_text(self.environ["AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE"])
        elif "AWS_CONTAINER_AUTHORIZATION_TOKEN" in self.environ:
            token = self.environ["AWS_CONTAINER_AUTHORIZATION_TOKEN"]
        headers = {"Accept": "application/json"}
        if token is not None:
            if "\r" in token or "\n" in token:
                raise ValueError("Auth token value is not a legal header value")
            headers["Authorization"] = token
        return headers

    @staticmethod
    def _check_url(url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme == "https":
            return
        try:
            if ipaddress.ip_address(parts.hostname or "").is_loopback:
                return
        except ValueError:
            pass
        if parts.hostname not in CONTAINER_ALLOWED_HOSTS:
            raise ValueError(f"Unsupported host '{parts.hostname}'.  Can only retrieve metadata from a loopback "
                             f"address or one of these hosts: {', '.join(CONTAINER_ALLOWED_HOSTS)}")

    async def _fetch(self, url: str) -> Fetched:
        try:
            headers = self._headers()
            self._check_url(url)
            data = await self._retrieve(url, headers)
        except MetadataRetrievalError as e:
            raise CredentialRetrievalError(provider=self.METHOD, error_msg=str(e)) from None
        return {"access_key": data["AccessKeyId"], "secret_key": data["SecretAccessKey"], "token": data["Token"],
                "expiry_time": data["Expiration"], "account_id": data.get("AccountId")}

    async def _retrieve(self, url: str, headers: Dict[str, str]) -> Dict[str, Any]:
        attempts = 0
        while True:
            try:
                return await self._once(url, headers)
            except MetadataRetrievalError:
                await _sleep(CONTAINER_SLEEP_SECONDS)
                attempts += 1
                if attempts >= CONTAINER_ATTEMPTS:
                    raise

    async def _once(self, url: str, headers: Dict[str, str]) -> Dict[str, Any]:
        try:
            response = await _get(url, headers=headers, timeout=CONTAINER_TIMEOUT_SECONDS)
        except self._RETRYABLE as e:
            raise MetadataRetrievalError(
                error_msg=f"Received error when attempting to retrieve container metadata: {e}") from None
        text = response.content.decode("utf-8")
        if response.status_code != 200:
            raise MetadataRetrievalError(
                error_msg=f"Received non 200 response {response.status_code} from container metadata: {text}")
        try:
            return json.loads(text)
        except ValueError:
            raise MetadataRetrievalError(
                error_msg="Unable to parse JSON returned from container metadata services") from None


class InstanceMetadataSource(Source):
    """utils.py InstanceMetadataFetcher: IMDSv2 token, role, keys; IMDSv1 when no token."""

    METHOD, CANONICAL_NAME = "iam-role", "Ec2InstanceMetadata"
    _RETRYABLE = ContainerSource._RETRYABLE
    _FIELDS = ("AccessKeyId", "SecretAccessKey", "Token", "Expiration")

    def __init__(self, cfg: AwsConfig):
        self.cfg = cfg
        self.timeout = float(cfg.variable("metadata_service_timeout", "AWS_METADATA_SERVICE_TIMEOUT", 1, int))
        self.attempts = cfg.variable("metadata_service_num_attempts", "AWS_METADATA_SERVICE_NUM_ATTEMPTS", 1, int)
        mode = cfg.variable("ec2_metadata_service_endpoint_mode", "AWS_EC2_METADATA_SERVICE_ENDPOINT_MODE")
        if mode is not None:
            if mode.lower() not in IMDS_ENDPOINT_MODES:
                raise InvalidIMDSEndpointModeError(mode=mode, valid_modes=IMDS_ENDPOINT_MODES)
            mode = mode.lower()
        elif ensure_boolean(cfg.variable("imds_use_ipv6", "AWS_IMDS_USE_IPV6", False)):
            mode = "ipv6"
        custom = cfg.variable("ec2_metadata_service_endpoint", "AWS_EC2_METADATA_SERVICE_ENDPOINT")
        base = custom or (IMDS_BASE_URL_IPV6 if mode == "ipv6" else IMDS_BASE_URL)
        if not _valid_uri(base):
            raise InvalidIMDSEndpointError(endpoint=base)
        self.base = base
        self.disabled = cfg.environ.get("AWS_EC2_METADATA_DISABLED", "false").lower() == "true"
        self.v1_disabled = ensure_boolean(cfg.variable("ec2_metadata_v1_disabled", "AWS_EC2_METADATA_V1_DISABLED",
                                                       False))
        self.proxy = None if kirak_http.ON_WORKERS else aws._proxy_for(base, None)

    def _url(self, path: str) -> str:
        return f"{self.base}{'' if self.base.endswith('/') else '/'}{path}"

    async def load(self) -> Optional[Keys]:
        fetched = await self._retrieve()
        if not fetched:
            return None
        return Keys(self.METHOD, fetched, self._refresh)

    async def _refresh(self) -> Fetched:
        fetched = await self._retrieve()
        missing = [k for k in ("access_key", "secret_key", "token", "expiry_time") if k not in fetched]
        if missing:
            raise CredentialRetrievalError(provider=self.METHOD, error_msg=(
                f"Credential refresh failed, response did not contain: {', '.join(missing)}"))
        return fetched

    async def _retrieve(self) -> Fetched:
        try:
            token = await self._token()
            role = (await self._request(IMDS_ROLE_PATH, token, json_body=False)).text
            data = json.loads((await self._request(IMDS_ROLE_PATH + role, token, json_body=True)).text)
        except (_RetriesExceeded, _BadIMDSRequest):
            return {}
        if not all(f in data for f in self._FIELDS):
            return {}
        fetched = {"role_name": role, "access_key": data["AccessKeyId"], "secret_key": data["SecretAccessKey"],
                   "token": data["Token"], "expiry_time": data["Expiration"]}
        self._extend_expiry(fetched)
        return fetched

    async def _token(self) -> Optional[str]:
        if self.disabled:
            raise _RetriesExceeded()
        headers = {"x-aws-ec2-metadata-token-ttl-seconds": IMDS_TOKEN_TTL}
        for _ in range(self.attempts):
            try:
                response = await _get(self._url(IMDS_TOKEN_PATH), method="PUT", headers=headers,
                                      timeout=self.timeout, proxy=self.proxy)
            except aws.ReadTimeoutError:
                return None
            except self._RETRYABLE:
                continue
            if response.status_code == 200:
                return response.text
            if response.status_code in (404, 403, 405):
                return None
            if response.status_code == 400:
                raise _BadIMDSRequest()
        return None

    async def _request(self, path: str, token: Optional[str], *, json_body: bool) -> httpx.Response:
        if self.disabled:
            raise _RetriesExceeded()
        if not token and self.v1_disabled:
            raise MetadataRetrievalError(
                error_msg="Unable to retrieve token for use in IMDSv2 call and IMDSv1 has been disabled")
        headers = {"x-aws-ec2-metadata-token": token} if token is not None else {}
        for _ in range(self.attempts):
            try:
                response = await _get(self._url(path), headers=headers, timeout=self.timeout, proxy=self.proxy)
            except self._RETRYABLE:
                continue
            if response.status_code != 200 or not response.content:
                continue
            if json_body:
                try:
                    json.loads(response.text)
                except ValueError:
                    continue
            return response
        raise _RetriesExceeded()

    @staticmethod
    def _extend_expiry(fetched: Fetched) -> None:
        """utils.py _evaluate_expiration: keys near expiry are used a little longer (static stability)."""
        try:
            expiry = datetime.strptime(fetched["expiry_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return
        # ec2_credential_refresh_window is the advisory window (credentials.py:120), plus jitter.
        offset = timedelta(seconds=ADVISORY_REFRESH_SECONDS + random.randint(120, 600))  # noqa: S311
        now = _now()
        if now >= expiry - offset:
            fetched["expiry_time"] = (now + offset).strftime("%Y-%m-%dT%H:%M:%SZ")


def _valid_uri(url: str) -> bool:
    """utils.py is_valid_uri: an http(s) URL with a host."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


# --------------------------------------------------------------------------------------------
# The chain (credentials.py create_credential_resolver)
# --------------------------------------------------------------------------------------------

async def _first(sources: List[Source]) -> Optional[Keys]:
    for source in sources:
        keys = await source.load()
        if keys is not None:
            return keys
    return None


class Resolver:
    """botocore's default chain for one process. region: the region of the client the lookup was
    made for, which STS calls go to (session.py _last_client_region_used)."""

    def __init__(self, cfg: AwsConfig, region: str):
        self.cfg = cfg
        self.region = region
        self.cache: Dict[str, Any] = {}
        self.profile = cfg.profile_name or "default"
        # The environment, container and legacy file sources read os.environ when they look, not a copy
        # (EnvProvider(), ContainerProvider(), ... with environ=None).
        env = os.environ if cfg.of_process else cfg.environ
        self.env = EnvSource(env)
        self.container = ContainerSource(env)
        self.instance = InstanceMetadataSource(cfg)

    def profile_sources(self, profile: str, *, disable_env: bool = False) -> List[Source]:
        cfg = self.cfg
        return [WebIdentitySource(self, profile, disable_env), SSOSource(self, profile),
                SharedCredentialsSource(cfg.credentials_file, profile), LoginSource(cfg, profile),
                ProcessSource(cfg, profile), ConfigFileSource(cfg.config_file, profile)]

    def sources(self) -> List[Source]:
        if kirak_http.ON_WORKERS:
            # A Worker has no files, processes or instance metadata: botocore's other sources can
            # only find nothing there.
            return [self.env]
        env = self.cfg.environ
        return [self.env, AssumeRoleSource(self, self.profile), *self.profile_sources(self.profile),
                Ec2CredentialsFileSource(env), BotoConfigSource(env), self.container, self.instance]

    def is_named_source(self, name: str) -> bool:
        return name in ("Environment", "EcsContainer", "Ec2InstanceMetadata")

    async def named_source(self, name: str) -> Optional[Keys]:
        """CanonicalNameCredentialSourcer, for credential_source."""
        source = {"Environment": self.env, "EcsContainer": self.container, "Ec2InstanceMetadata": self.instance}[name]
        return await source.load()

    async def resolve(self) -> Optional[Keys]:
        return await _first(self.sources())


_resolver: Optional[Resolver] = None
_keys: Optional[Keys] = None
_resolve_lock: Optional[asyncio.Lock] = None


async def default_credentials(region: str) -> Optional[Keys]:
    """The keys boto3's default session found, looked up once per process (session.get_credentials)
    for the region of the first client that needed them; while none are found, each client looks
    again, as the session keeps only keys it found."""
    global _resolver, _keys, _resolve_lock
    if _resolve_lock is None:
        _resolve_lock = asyncio.Lock()
    async with _resolve_lock:
        if _resolver is None:
            config().scoped()  # a named profile that does not exist fails here, as at boto3.client()
            _resolver = Resolver(config(), region)
        if _keys is None:
            _keys = await _resolver.resolve()
    return _keys


def credential_source(region: str) -> aws.CredentialSource:
    """What an AwsClient signs with when the instance has no keys of its own: the keys found the
    first time it asks, kept for its life, as a boto3 client keeps what it was created with."""
    found: List[Optional[Keys]] = []

    async def source() -> Optional[aws.Credentials]:
        if not found:
            found.append(await default_credentials(region))
        keys = found[0]
        return None if keys is None else await keys()

    return source


def static_credentials(access_key: str, secret_key: str, token: Optional[str] = None) -> aws.CredentialSource:
    keys = aws.Credentials(access_key, secret_key, token)

    async def source() -> Optional[aws.Credentials]:
        return keys

    return source
