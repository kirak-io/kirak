# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Standardized error response format for the Kirak Framework

This module provides a consistent error response structure across all
framework modules, replacing the previous inconsistent formats.

Standard Error Response Format:
{
    "statusCode": 400,
    "status": "error",
    "error": "VALIDATION_ERROR",
    "message": "Email field is required",
    "data": null
}

Usage:
    from kirak.core.error_response import create_error_response
    from kirak.core.exceptions import ValidationError

    try:
        # ... operation ...
    except ValidationError as e:
        response = create_error_response(e)
        return JSONResponse(status_code=e.status_code, content=response)
"""
from typing import Optional, Dict, Any
from pydantic import BaseModel, ConfigDict


class ErrorResponse(BaseModel):
    """Standardized error response model

    All error responses in the framework use this consistent structure.

    Attributes:
        statusCode: HTTP status code
        status: Always "error" for error responses
        error: Machine-readable error code
        message: Human-readable error message
        data: Additional error context (null for errors)
    """
    model_config = ConfigDict(json_schema_extra={
        "example": {
            "statusCode": 400,
            "status": "error",
            "error": "VALIDATION_ERROR",
            "message": "Invalid email format",
            "data": None,
        }
    })

    statusCode: int
    status: str = "error"
    error: str
    message: str
    data: Optional[Dict[str, Any]] = None


def create_error_response(
    exception: Exception,
    status_code: Optional[int] = None,
    error_code: Optional[str] = None
) -> Dict[str, Any]:
    """Create standardized error response from exception

    Converts any exception into the standard error response format.
    Handles both KirakException and generic Exception types.

    Args:
        exception: The exception that occurred
        status_code: Override status code (optional)
        error_code: Override error code (optional)

    Returns:
        Dictionary in standard error format
    """
    # Import here to avoid circular dependency
    from .exceptions import KirakException

    if isinstance(exception, KirakException):
        body = {
            "statusCode": status_code or exception.status_code,
            "status": "error",
            "error": error_code or exception.code,
            "message": exception.message,
            "data": None,
        }
        if exception.details:
            body["details"] = exception.details
        return body

    # Generic exception - don't expose internal details
    return {
        "statusCode": status_code or 500,
        "status": "error",
        "error": error_code or "INTERNAL_ERROR",
        "message": "An internal error occurred",
        "data": None,
    }


def create_success_response(
    data: Any,
    message: str = "Success",
    status_code: int = 200
) -> Dict[str, Any]:
    """Create standardized success response

    Provides consistent format for successful operations.

    Args:
        data: The response data
        message: Success message (optional)
        status_code: HTTP status code (default: 200)

    Returns:
        Dictionary in standard success format
    """
    return {
        "statusCode": status_code,
        "status": "success",
        "message": message,
        "data": data,
    }
