# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""DigitalOcean Spaces storage provider (S3-compatible)."""

import re
from typing import Any, Dict, Optional

from kirak.catalog.specs import storage as _specs
from kirak.core.provider_check import CREDENTIALS_MALFORMED, OFFLINE, CheckResult

from .s3 import AwsS3Provider

SPACES_ENDPOINT = "https://{region}.digitaloceanspaces.com"
SPACES_PUBLIC_URL = "https://{bucket}.{region}.digitaloceanspaces.com"
# Spaces objects are private unless uploaded with a public ACL.
SPACES_DEFAULT_ACL = "public-read"
_REGION = re.compile(r"^[a-z]+[0-9]+$")  # nyc3, fra1, sgp1, ...


class SpacesProvider(AwsS3Provider):
    """
    DigitalOcean Spaces storage provider.

    aws_region (e.g. fra1) picks the endpoint. Uploads are sent with acl public-read
    unless acl says otherwise, and returned URLs use the bucket's own host
    (https://<bucket>.<region>.digitaloceanspaces.com) unless public_url is set, e.g.
    to the Spaces CDN (https://<bucket>.<region>.cdn.digitaloceanspaces.com).

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "spaces"
    SECRET_FIELDS = _specs.SPACES.secret_fields
    CHECK_LABEL = "DigitalOcean Spaces"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        region = config.get("aws_region")
        defaults = {"acl": SPACES_DEFAULT_ACL}
        if region and not config.get("endpoint_url"):
            defaults["endpoint_url"] = SPACES_ENDPOINT.format(region=region)
            defaults["public_url"] = SPACES_PUBLIC_URL.format(bucket=config.get("aws_bucket"), region=region)
        super().__init__({**config, **{k: v for k, v in defaults.items() if not config.get(k)}}, storage)
        self._require("aws_region", "access_key", "secret_key")  # no AWS credential chain for Spaces

    def _check_offline(self) -> Optional[CheckResult]:
        # A mistyped region would otherwise show up as an unreachable host.
        if not _REGION.match(self.region):
            return CheckResult.failed(CREDENTIALS_MALFORMED, f"aws_region '{self.region}' is not a Spaces region "
                                                             f"such as nyc3 or fra1", layer=OFFLINE)
        return None
