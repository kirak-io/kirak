# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, Optional

from fastapi import Request


async def get_webhook_params(
    service: str,
    request: Request,
    signature_header: Optional[str],
) -> Dict[str, Any]:
    """
    Extract and prepare webhook parameters from request.

    Args:
        service: provider instance name from the URL (/webhook/{service}).
        signature_header: the provider's WEBHOOK_SIGNATURE_HEADER, or None.
    """
    payload = await request.body()
    signature = request.headers.get(signature_header) if signature_header else None

    return {
        "service": service,
        "payload": payload,
        "signature": signature,
        "headers": dict(request.headers),
        "query": dict(request.query_params)
    }
