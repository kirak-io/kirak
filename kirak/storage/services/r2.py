# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Cloudflare R2 storage provider (S3-compatible)."""

import re
from typing import Any, Dict, Optional

from kirak.catalog.specs import storage as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import CREDENTIALS_MALFORMED, OFFLINE, CheckResult

from .s3 import AwsS3Provider

# Jurisdiction -> what goes between the account id and the domain in the endpoint.
R2_JURISDICTIONS = {"default": "", "eu": ".eu", "fedramp": ".fedramp"}
R2_ENDPOINT = "https://{account_id}{jurisdiction}.r2.cloudflarestorage.com"
# SigV4 needs a region to sign with; R2 ignores it.
R2_REGION = "auto"
_ACCOUNT_ID = re.compile(r"^[0-9a-f]{32}$")


class R2Provider(AwsS3Provider):
    """
    Cloudflare R2 storage provider.

    The S3 endpoint is built from account_id and jurisdiction. That endpoint is never
    publicly readable, so returned URLs are public only with public_url set (an r2.dev
    subdomain or a custom domain bound to the bucket). R2 has no object ACLs.

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "r2"
    SECRET_FIELDS = _specs.R2.secret_fields
    CHECK_LABEL = "Cloudflare R2"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        jurisdiction = config.get("jurisdiction") or "default"
        defaults = {"aws_region": R2_REGION}
        if config.get("account_id"):
            defaults["endpoint_url"] = R2_ENDPOINT.format(account_id=config["account_id"],
                                                          jurisdiction=R2_JURISDICTIONS.get(jurisdiction, ""))
        super().__init__({**config, **{k: v for k, v in defaults.items() if not config.get(k)}}, storage)
        self._require("account_id", "access_key", "secret_key")  # no AWS credential chain for R2
        if jurisdiction not in R2_JURISDICTIONS:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' has jurisdiction '{jurisdiction}'; "
                f"use one of: {', '.join(R2_JURISDICTIONS)}",
                config_key=f"storage.providers.{self.instance_name}.jurisdiction",
            )
        if self.acl:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' sets acl, but R2 has no object ACLs: "
                f"make the bucket public in Cloudflare and set public_url",
                config_key=f"storage.providers.{self.instance_name}.acl",
            )

    def _check_offline(self) -> Optional[CheckResult]:
        # A mistyped account id would otherwise show up as an unreachable host.
        if not _ACCOUNT_ID.match(self.config["account_id"]):
            return CheckResult.failed(CREDENTIALS_MALFORMED, "account_id must be 32 lowercase hex characters",
                                      layer=OFFLINE)
        return None
