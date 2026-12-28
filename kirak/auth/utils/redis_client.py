# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
# Re-exports the shared Redis client from core so auth utilities keep working
# without changes. The implementation and singleton live in kirak.core.utils.redis_client.
from kirak.core.utils.redis_client import get_redis_client, close_redis_client

__all__ = ["get_redis_client", "close_redis_client"]
