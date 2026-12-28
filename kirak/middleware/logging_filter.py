# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Logging filter to add request context to log records

This filter automatically adds request_id and user_id to every log record,
enabling correlation of logs across different modules and operations.
"""
import logging
from .request_context import get_request_id, get_user_id
from ..core.redact import redact_text


class RequestContextFilter(logging.Filter):
    """Filter that adds request context to log records

    This filter adds the following fields to every log record:
    - request_id: Unique identifier for the current request
    - user_id: ID of the authenticated user (if available)

    If these values are not available (e.g., during startup),
    they default to '-' to maintain consistent log formatting.

    Usage:
        logger = logging.getLogger(__name__)
        logger.addFilter(RequestContextFilter())

        # Log format should include these fields:
        # "%(asctime)s - [%(request_id)s] - %(name)s - %(levelname)s - [user:%(user_id)s] - %(message)s"
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Add request context to the log record

        Args:
            record: The log record to be filtered

        Returns:
            True (always allow the record to be logged)
        """
        # Add request_id from context, or '-' if not available
        record.request_id = get_request_id() or '-'

        # Add user_id from context, or '-' if not available
        record.user_id = get_user_id() or '-'

        return True


class RedactionFilter(logging.Filter):
    """Filter that masks emails, passwords, tokens, and API keys out of log
    messages before any handler sees them -- covers both the shared log
    file (log tools read it raw) and monitoring's captured logs table.

    Usage:
        logger.addFilter(RedactionFilter())
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # Resolve msg % args now, then clear args -- otherwise a redacted
        # msg containing literal '%' from a masked value could break a
        # second %-formatting pass by a handler/formatter downstream.
        record.msg = redact_text(record.getMessage())
        record.args = None
        return True
