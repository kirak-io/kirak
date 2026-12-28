# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Utilities Module for KIRAK Operations

Shared utilities and helper functions used across all operations:
- validators: Field validation and type checking
- model_manager: Model configuration management  
- query_builder: SQL query construction utilities
"""

from .validators import ModelValidator
from .model_manager import ModelManager
from .query_builder import parse_field_operator, build_condition

# Define public API
__all__ = [
    'ModelValidator',
    'ModelManager', 
    'parse_field_operator',
    'build_condition',
    'build_order_by_clause',
    'get_searchable_fields'
]

# Package constants
UTILS_VERSION = "1.0.0"

# Supported field types and operators
SUPPORTED_FIELD_TYPES = ["string", "integer", "float", "boolean", "timestamp", "array"]
SUPPORTED_OPERATORS = ["=", ">", "<", ">=", "<=", "!=", "LIKE", "IN", "BETWEEN", "IS NULL", "IS NOT NULL"]

# Optional: Validation on package import
import logging
logger = logging.getLogger(__name__)
logger.debug("KIRAK Utils package initialized")
