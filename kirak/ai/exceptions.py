# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""AI module exceptions."""

from ..core.exceptions import KirakException


class AIException(KirakException):
    """Base exception for AI module."""

    def __init__(self, message: str, code: str = "AI_ERROR", status_code: int = 500):
        super().__init__(message, code, status_code)


class AIServiceError(AIException):
    """Raised when AI service API call fails."""

    def __init__(self, message: str):
        super().__init__(
            message=message,
            code="AI_SERVICE_ERROR",
            status_code=500
        )


class AIConfigurationError(AIException):
    """Raised when AI service configuration is invalid."""

    def __init__(self, message: str):
        super().__init__(
            message=message,
            code="AI_CONFIGURATION_ERROR",
            status_code=500
        )


class AIValidationError(AIException):
    """Raised when AI request validation fails."""

    def __init__(self, message: str, field: str = None):
        super().__init__(
            message=message,
            code="AI_VALIDATION_ERROR",
            status_code=400
        )
        self.field = field


class AITimeoutError(AIException):
    """Raised when AI service request times out."""

    def __init__(self, message: str = "AI service request timed out"):
        super().__init__(
            message=message,
            code="AI_TIMEOUT_ERROR",
            status_code=504
        )


class ToolFailure(AIException):
    """Raise inside a tool function for a recoverable failure.

    Call to_model_retry() and raise the result so the LLM sees the error
    message and can retry or adjust its approach:

        raise ToolFailure("order not found").to_model_retry()
    """

    def __init__(self, message: str):
        super().__init__(message=message, code="TOOL_FAILURE", status_code=500)

    def to_model_retry(self):
        from pydantic_ai import ModelRetry
        return ModelRetry(self.message)
