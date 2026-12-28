# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Unit tests for the PostgreSQL SQL dialect."""

from kirak.core.database.dialects.postgres import PostgresDialect


class TestEpochNow:
    def test_contains_floor(self):
        # PostgreSQL's float-to-BIGINT cast rounds to nearest rather than
        # truncates. FLOOR() prevents jobs from starting up to 0.5 s early.
        expr = PostgresDialect().epoch_now()
        assert "FLOOR(" in expr

    def test_extracts_epoch(self):
        expr = PostgresDialect().epoch_now()
        assert "EXTRACT(EPOCH FROM" in expr

    def test_casts_to_bigint(self):
        expr = PostgresDialect().epoch_now()
        assert "::BIGINT" in expr.upper()
