# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Backblaze B2 storage provider (S3-compatible)."""

import re
from typing import Any, Dict, Optional

from kirak.catalog.specs import storage as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import CREDENTIALS_MALFORMED, OFFLINE, CheckResult

from .s3 import AwsS3Provider

B2_ENDPOINT = "https://s3.{region}.backblazeb2.com"
_REGION = re.compile(r"^[a-z]+-[a-z]+-[0-9]{3}$")  # us-west-004, eu-central-003, ...


class B2Provider(AwsS3Provider):
    """
    Backblaze B2 storage provider.

    aws_region (e.g. us-west-004, shown as the bucket's S3 endpoint in Backblaze) picks the
    endpoint. B2 sets ACLs per bucket only: objects inherit the bucket's, and a different
    object ACL is refused (403), so acl must stay unset. Returned URLs are
    https://s3.<region>.backblazeb2.com/<bucket>/<path>, public when the bucket is.

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "b2"
    SECRET_FIELDS = _specs.B2.secret_fields
    CHECK_LABEL = "Backblaze B2"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        region = config.get("aws_region")
        defaults = {}
        if region:
            defaults["endpoint_url"] = B2_ENDPOINT.format(region=region)
        super().__init__({**config, **{k: v for k, v in defaults.items() if not config.get(k)}}, storage)
        self._require("aws_region", "access_key", "secret_key")  # no AWS credential chain for B2
        if self.acl:
            raise ConfigurationError(
                f"Storage provider '{self.instance_name}' sets acl, but B2 sets ACLs per bucket and refuses a "
                f"different one on a file: make the bucket public or private in Backblaze instead",
                config_key=f"storage.providers.{self.instance_name}.acl",
            )

    def _check_offline(self) -> Optional[CheckResult]:
        # A mistyped region would otherwise show up as an unreachable host.
        if not _REGION.match(self.region):
            return CheckResult.failed(CREDENTIALS_MALFORMED, f"aws_region '{self.region}' is not a B2 region such "
                                                             f"as us-west-004", layer=OFFLINE)
        return None
