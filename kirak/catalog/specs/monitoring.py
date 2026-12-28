# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Monitoring module."""
from kirak.catalog.types import EnvVarSpec, ErrorCodeSpec, ModuleSpec

MODULE = ModuleSpec(
    name="monitoring",
    summary="Request metrics, slow requests, captured logs, audit and AI run records in a local "
            "SQLite file, with retention and read endpoints for dashboards.",
    pip_extra="monitoring",
    install_check="aiosqlite",
    manifest_section="monitoring",
    env_vars=(
        EnvVarSpec("KIRAK_MONITORING_INGESTION_KEY",
                   "Bearer token required on every /monitoring/* endpoint except /monitoring/ping. "
                   "Unset: those endpoints answer 503."),
    ),
    api_notes=(
        "Every route except `/ping` needs `Authorization: Bearer <KIRAK_MONITORING_INGESTION_KEY>`, "
        "not a user's access token.",
    ),
    error_codes=(
        ErrorCodeSpec("MONITORING_NO_STORE", 501,
                      "The app keeps no monitoring records to read: `monitoring.sinks` has no `sqlite` "
                      "(stdout only). Every read endpoint answers this; `/ping` and `/health` still work. "
                      "Not temporary, so do not retry."),
    ),
    system_api=True,
)
