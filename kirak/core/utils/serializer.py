# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import json
import re
from datetime import datetime, timezone
from typing import Dict, Any, Tuple, Optional


def encode_json_value(field_name: str, value: Any) -> str:
    """A json field's value as JSON text. Raises ValueError for a value JSON cannot hold."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError(f"Field {field_name} must be a JSON value") from None


def datetime_text(value: datetime) -> str:
    """A date-time as RFC 3339 text in UTC ("2026-12-20T18:29:20Z"). One without a time zone is
    UTC, as Kirak stores it; without the Z a browser would read it as local time."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return f"{value.isoformat()}Z"


class ModelSerializer:

    @staticmethod
    def serialize_db_result(data):
        """
        Universal serializer for database results
        Handles single rows, lists of rows, and nested structures
        """
        if data is None:
            return None

        # Handle list of rows (most common case)
        if isinstance(data, list):
            return [ModelSerializer.serialize_db_result(item) for item in data]

        # Handle single row (dictionary)
        if isinstance(data, dict):
            serialized = {}
            for key, value in data.items():
                serialized[key] = ModelSerializer.serialize_value(value)
            return serialized

        # Handle single value
        return ModelSerializer.serialize_value(data)

    @staticmethod
    def serialize_value(value):
        """Convert individual values to JSON-serializable format"""
        if isinstance(value, bool):
            return value

        elif isinstance(value, int):
            return value

        elif isinstance(value, datetime):
            return datetime_text(value)

        elif hasattr(value, 'isoformat'):
            return value.isoformat()

        # Handle Decimal objects
        elif hasattr(value, '__float__'):
            return float(value)

        # Handle bytes objects (common with some databases)
        elif isinstance(value, bytes):
            try:
                return value.decode('utf-8')
            except UnicodeDecodeError:
                return str(value)

        # Handle other objects that might not be serializable
        elif hasattr(value, '__dict__'):
            return str(value)

        # Return as-is for basic types (str, int, float, bool, None)
        return value

    @staticmethod
    def format_api_response(data, status=200, message="success", pagination=None):
        """Standard success envelope."""
        return {
            "statusCode": status,
            "status": "success",
            "message": message,
            "data": ModelSerializer.serialize_db_result(data),
            "pagination": pagination,
        }

    @staticmethod
    def format_error_response(message, status=500, error="ERROR", data=None):
        """Standard error envelope."""
        return {
            "statusCode": status,
            "status": "error",
            "error": error,
            "message": message,
            "data": data,
        }

    @staticmethod
    def format_multiselect_output(model_config, data):
        """Convert json and multiselect fields, stored as JSON text, back to objects and arrays"""
        if isinstance(data, list):
            # Handle list of records
            for row in data:
                ModelSerializer._process_multiselect_row(model_config, row)
        elif isinstance(data, dict):
            # Handle single record
            ModelSerializer._process_multiselect_row(model_config, data)

        return data

    @staticmethod
    def encode_json_columns(model_config, data):
        """The values of one record to write, as the database stores them: a json field's value,
        any JSON value, as JSON text (Postgres JSONB takes only text, and MySQL / SQLite TEXT
        would keep a scalar's str()), and a list or dict in any other field (multiselect) too.
        A json value that is not JSON-serializable raises ValueError."""
        fields = model_config.get("schema", {})
        for key, val in data.items():
            if val is None:
                continue
            if fields.get(key, {}).get("type") == "json":
                data[key] = encode_json_value(key, val)
            elif isinstance(val, (list, dict)):
                data[key] = json.dumps(val, ensure_ascii=False)
        return data

    @staticmethod
    def _process_multiselect_row(model_config, row):
        """Process a single row for json and multiselect fields"""
        for field_name, field_config in model_config.get("schema", {}).items():
            if not ModelSerializer._is_json_field(field_config):
                continue
            val = row.get(field_name)
            if not isinstance(val, str):
                continue
            try:
                decoded = json.loads(val)
            except (json.JSONDecodeError, ValueError):
                continue  # Text written outside Kirak, not JSON: returned as it is.
            # A json field holds any JSON value; a multiselect only a list.
            if field_config.get("type") == "json" or isinstance(decoded, (dict, list)):
                row[field_name] = decoded

    @staticmethod
    def _is_json_field(field_config):
        return field_config.get("type") in ("json", "multiselect")
