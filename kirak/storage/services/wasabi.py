# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Wasabi storage provider (S3-compatible)."""

from typing import Any, Dict

from .s3 import AwsS3Provider

# Wasabi default endpoint -- can be overridden with endpoint_url in the kirak.json provider entry
WASABI_DEFAULT_ENDPOINT = "https://s3.wasabisys.com"


class WasabiProvider(AwsS3Provider):
    """
    Wasabi cloud storage provider.

    Wasabi is fully S3-compatible so this simply inherits AwsS3Provider
    and sets the correct endpoint_url. All other behaviour is identical.

    Default endpoint: https://s3.wasabisys.com
    Override with "endpoint_url" in the kirak.json provider entry, e.g.
    https://s3.us-east-2.wasabisys.com

    Requires: pip install kirak[storage]
    """

    TYPE_NAME = "wasabi"
    CHECK_LABEL = "Wasabi"

    def __init__(self, config: Dict[str, Any], storage: Any = None):
        # Inject Wasabi default endpoint if not explicitly set
        if not config.get("endpoint_url"):
            config = {**config, "endpoint_url": WASABI_DEFAULT_ENDPOINT}
        super().__init__(config, storage)
