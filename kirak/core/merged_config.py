# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Shared helper for merging manifest (non-secrets) + env secrets into one config object."""
from __future__ import annotations

import dataclasses
from typing import Any, Dict


class MergedConfig:
    """
    Unified config object combining manifest non-secrets and env-based secrets.

    Supports attribute access (config.field), .dict(), and .model_dump() so
    that module code and provider factories don't need to distinguish sources.
    """

    def __init__(self, manifest_section: Any, secrets: Any) -> None:
        if dataclasses.is_dataclass(manifest_section):
            for f in dataclasses.fields(manifest_section):
                object.__setattr__(self, f.name, getattr(manifest_section, f.name))
        elif isinstance(manifest_section, dict):
            for k, v in manifest_section.items():
                object.__setattr__(self, k, v)

        # Secrets override (env always wins for secret fields)
        if secrets is not None:
            secret_dict = (
                secrets.model_dump()
                if hasattr(secrets, "model_dump")
                else vars(secrets)
            )
            for k, v in secret_dict.items():
                if not k.startswith("_"):
                    object.__setattr__(self, k, v)

    def dict(self) -> Dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_")}

    def model_dump(self) -> Dict[str, Any]:
        return self.dict()
