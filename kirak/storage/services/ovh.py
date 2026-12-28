# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""OVHcloud Object Storage provider (S3-compatible)."""

import re
from typing import Any, Dict, Optional

from kirak.catalog.specs import storage as _specs
from kirak.core.provider_check import CREDENTIALS_MALFORMED, OFFLINE, CheckResult

from .s3 import AwsS3Provider

OVH_ENDPOINT = "https://s3.{region}.io.cloud.ovh.net"
OVH_PUBLIC_URL = "https://{bucket}.s3.{region}.io.cloud.ovh.net"
_REGION = re.compile(r"^[a-z]+(-[a-z]+)*$")  # gra, sbg, de, eu-west-par, ...


class OvhProvider(AwsS3Provider):
    """
    OVHcloud Object Storage provider.

    aws_region (e.g. gra, de, eu-west-par) picks the endpoint and is the signing region.
    Returned URLs use the bucket's own host (https://<bucket>.s3.<region>.io.cloud.ovh.net)
    unless public_url is set.

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "ovh"
    SECRET_FIELDS = _specs.OVH.secret_fields
    CHECK_LABEL = "OVHcloud Object Storage"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        region = config.get("aws_region")
        defaults = {}
        if region and not config.get("endpoint_url"):
            defaults["endpoint_url"] = OVH_ENDPOINT.format(region=region)
            defaults["public_url"] = OVH_PUBLIC_URL.format(bucket=config.get("aws_bucket"), region=region)
        super().__init__({**config, **{k: v for k, v in defaults.items() if not config.get(k)}}, storage)
        self._require("aws_region", "access_key", "secret_key")  # no AWS credential chain for OVHcloud

    def _check_offline(self) -> Optional[CheckResult]:
        # A mistyped region would otherwise show up as an unreachable host.
        if not _REGION.match(self.region):
            return CheckResult.failed(CREDENTIALS_MALFORMED, f"aws_region '{self.region}' is not an OVHcloud region "
                                                             f"such as gra, de or eu-west-par", layer=OFFLINE)
        return None
