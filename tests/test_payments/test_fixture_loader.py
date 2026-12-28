# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The payment_fixture loader used by the provider webhook tests."""


async def test_load_fixture_reads_headers_body_and_query(payment_fixture):
    fixture = payment_fixture("_example", "sample")

    assert fixture["headers"] == {"x-example-signature": "abc123"}
    assert isinstance(fixture["body"], str)
    assert fixture["query"] == {"data.id": "123"}
