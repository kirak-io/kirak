# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Cubbit DS3 storage provider (S3-compatible, EU)."""

from typing import Any, Dict

from kirak.catalog.specs import storage as _specs

from .s3 import AwsS3Provider

# A custom tenant uses https://s3.<tenant>.cubbit.eu instead.
CUBBIT_DEFAULT_ENDPOINT = "https://s3.cubbit.eu"
CUBBIT_REGION = "eu-west-1"


class CubbitProvider(AwsS3Provider):
    """
    Cubbit DS3 storage provider.

    Fully S3-compatible, so only the endpoint and region defaults differ from
    AwsS3Provider.

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "cubbit"
    SECRET_FIELDS = _specs.CUBBIT.secret_fields
    CHECK_LABEL = "Cubbit"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        defaults = {"endpoint_url": CUBBIT_DEFAULT_ENDPOINT, "aws_region": CUBBIT_REGION}
        super().__init__({**config, **{k: v for k, v in defaults.items() if not config.get(k)}}, storage)
        self._require("access_key", "secret_key")  # no AWS credential chain for Cubbit
