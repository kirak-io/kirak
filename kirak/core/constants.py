# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""HTTP status code constants for the Kirak framework

Provides semantic constants for HTTP status codes to ensure consistency
and correctness across the framework.

Usage:
    from kirak.core.constants import HTTPStatus

    return JSONResponse(status_code=HTTPStatus.OK, content=data)
"""
from enum import IntEnum


class HTTPStatus(IntEnum):
    """HTTP status code constants

    Use these constants instead of hardcoded integers for better
    readability and semantic correctness.
    """

    # Success codes (2xx)
    OK = 200
    CREATED = 201
    ACCEPTED = 202
    NO_CONTENT = 204

    # Client error codes (4xx)
    BAD_REQUEST = 400
    UNAUTHORIZED = 401
    FORBIDDEN = 403
    NOT_FOUND = 404
    METHOD_NOT_ALLOWED = 405
    CONFLICT = 409
    UNPROCESSABLE_ENTITY = 422

    # Server error codes (5xx)
    INTERNAL_SERVER_ERROR = 500
    NOT_IMPLEMENTED = 501
    BAD_GATEWAY = 502
    SERVICE_UNAVAILABLE = 503
