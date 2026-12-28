# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Monitoring module secrets -- loaded from environment variables only.

Non-secret monitoring configuration (db_path, retention_days, sample_rate,
etc.) lives in kirak.json under the "monitoring" key.
"""

from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class MonitoringConfig(BaseSettings):
    """
    Monitoring module secrets. All fields are read from env vars with
    KIRAK_MONITORING_ prefix.

    Non-secret config is in kirak.json -> monitoring section.

    Optional:
        KIRAK_MONITORING_INGESTION_KEY -- bearer token required on every
            /monitoring/* endpoint except /monitoring/ping.
    """

    model_config = SettingsConfigDict(
        env_prefix="KIRAK_MONITORING_",
        env_file=".env",
        case_sensitive=False,
        extra="ignore",
    )

    ingestion_key: Optional[str] = None
