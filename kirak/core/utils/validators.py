# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import re
import base64
import json
import uuid
from datetime import date, datetime
from typing import Dict, Any, List, Tuple, Optional
from email_validator import validate_email

from .serializer import encode_json_value

# A write the database refused for a constraint the checks before it could not see: a unique
# value another request took in the meantime, or a reference to a row that does not exist.
CONSTRAINT_MESSAGE = "The value of a unique field is already taken, or a reference points to a record that does not exist"

# The columns a unique violation names, in each database's error text. MySQL names the index
# instead: a field's own UNIQUE constraint is named after the column, an index (or a unique
# field added later) uq_<table>_<columns> (kirak.cli.ddl, kirak.cli.diff).
_POSTGRES_KEY = re.compile(r"Key \(([^)]+)\)=\(")                           # detail
_SQLITE_KEY = re.compile(r"UNIQUE constraint failed: ([\w.]+(?:, [\w.]+)*)$")
_MYSQL_KEY = re.compile(r"Duplicate entry '.*' for key '(?:[^'.]+\.)?([^']+)'")
_UNIQUE_INDEX_PREFIX = "uq_"


def _exists_message(model_config: Dict, columns: List[str], data: Dict) -> Optional[str]:
    """"<Label> '<value>' already exists" for one column; for several, "the combination <Label>
    '<value>', ... already exists". None when the write did not set every column."""
    if any(column not in data for column in columns):
        return None
    fields = model_config.get("schema", {})
    labels = [fields.get(column, {}).get("label", column) for column in columns]
    values = ", ".join(f"{label} '{data[column]}'" for label, column in zip(labels, columns))
    if len(columns) > 1:
        values = f"the combination {values}"
    return f"Validation failed for {', '.join(labels)}: {values} already exists"


def _unique_keys(model_config: Dict) -> List[List[str]]:
    """The column lists a model declares unique: each unique field, then each unique index."""
    keys = [[name] for name, config in model_config.get("schema", {}).items() if config.get("unique")]
    for entry in model_config.get("indexes") or []:
        if entry.get("unique") and entry.get("columns"):
            keys.append(list(entry["columns"]))
    return keys


def unique_key_message(model_config: Dict, columns: List[str], data: Dict) -> Optional[str]:
    """"<Label> '<value>' already exists" when columns are a unique field or unique index of the
    model and the write set them, else None. The model's tenant column is left out of a key with
    other columns: the caller knows its own tenant."""
    key = next((key for key in _unique_keys(model_config) if set(key) == set(columns)), None)
    if key is None:
        return None
    tenant = model_config.get("tenant")
    named = [column for column in key if column != tenant] if isinstance(tenant, str) else key
    return _exists_message(model_config, named or key, data)


def _mysql_key_columns(model_config: Dict, table: str, key_name: str) -> Optional[List[str]]:
    """The unique key MySQL's index name stands for: a unique field's own constraint is named
    after the column, an index uq_<table>_<columns> (kirak.cli.ddl)."""
    for columns in _unique_keys(model_config):
        if [key_name] == columns or key_name == f"{_UNIQUE_INDEX_PREFIX}{table}_{'_'.join(columns)}":
            return columns
    return None


def _violated_key(model_config: Dict, table: str, text: str) -> Optional[List[str]]:
    """The model's unique key a database error names, or None when it names none of them."""
    match = _MYSQL_KEY.search(text)
    if match:
        return _mysql_key_columns(model_config, table, match.group(1))
    match = _POSTGRES_KEY.search(text)
    if match:
        columns = [column.strip().strip('"') for column in match.group(1).split(",")]
    else:
        match = _SQLITE_KEY.search(text)
        if not match:
            return None
        columns = [column.split(".")[-1] for column in match.group(1).split(", ")]
    return columns if columns in _unique_keys(model_config) else None


def constraint_violation_message(model_config: Dict, table: str, error: Exception, data: Dict) -> str:
    """The 400 message for a write to table the database refused for a constraint: it names the
    unique field or index columns and the values the write set (unique_key_message), else
    CONSTRAINT_MESSAGE."""
    original = getattr(error, "original_error", None) or error
    text = f"{getattr(original, 'detail', None) or ''}\n{original}"
    columns = _violated_key(model_config, table, text)
    if not columns:
        return CONSTRAINT_MESSAGE
    return unique_key_message(model_config, columns, data) or CONSTRAINT_MESSAGE


class ModelValidator:
    @staticmethod
    def validate_field_type(field_name: str, value: Any, field_type: str) -> Any:
        """Convert and validate field types"""
        if value is None:
            return value
    
        try:
            if field_type == "integer":
                return int(value)
            elif field_type == "float":
                return float(value)
            elif field_type == "string":
                if isinstance(value, (dict, list)):
                    return json.dumps(value)
                return str(value)
            elif field_type == "boolean":
                if isinstance(value, bool):
                    return value
                return str(value).lower() in ("true", "1", "yes", "on")
            elif field_type in ("timestamp", "datetime"):
                if isinstance(value, str):
                    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
                elif isinstance(value, datetime):
                    dt = value
                else:
                    return value
                # Convert to naive UTC datetime for PostgreSQL compatibility
                # asyncpg has issues with offset-aware datetimes in some cases
                if dt.tzinfo is not None:
                    from datetime import timezone
                    dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
                return dt
            elif field_type == "date":
                if isinstance(value, str):
                    return date.fromisoformat(value)
                return value
            elif field_type == "array":
                if not isinstance(value, list):
                    raise ValueError(f"Field {field_name} must be an array")
                return value
            elif field_type == "multiselect":
                return value
            elif field_type == "json":
                encode_json_value(field_name, value)  # refused here, not by the database
                return value
            elif field_type == "uuid":
                return str(uuid.UUID(str(value)))
            elif field_type == "email":
                # Syntax only: a DNS lookup on every write would make saving depend on the network.
                validate_email(str(value), check_deliverability=False)
                return value
            else:
                return value
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid {field_type} value for field {field_name}: {value}")

    @staticmethod
    def missing_required_fields(model_config: Dict, data: Dict) -> List[str]:
        """Labels of required fields a create leaves out. validate_field_value only sees the
        fields that were sent; a missing one would reach the database's NOT NULL constraint.
        A field with a default is filled by the database (the migration sets DEFAULT)."""
        missing = []
        for name, config in model_config.get("schema", {}).items():
            if not config.get("required") or config.get("default") is not None or name in data:
                continue
            missing.append(config.get("label", name))
        return missing

    @staticmethod
    def validate_field_value(model_config: Dict, field_name: str, value: Any, action: str = "create") -> Tuple[str, Any]:
        """Complete field validation based on model configuration"""
        fields = model_config.get("schema", {})
        field_config = fields.get(field_name, {})

        # Required validation
        if field_config.get("required", False) and (value is None or value == ""):
            label = field_config.get("label", field_name)
            raise ValueError(f"{label} is required")

        if value is None or value == "":
            return field_name, value
        
        # Type validation
        field_type = field_config.get("type", "string")
        validated_value = ModelValidator.validate_field_type(field_name, value, field_type)

        # String validations
        if field_type == "string" and isinstance(validated_value, str):
            # Length validation
            min_length = field_config.get("min_length")
            max_length = field_config.get("max_length")
            
            if min_length and len(validated_value) < min_length:
                raise ValueError(f"Field {field_name} must be at least {min_length} characters")
            if max_length and len(validated_value) > max_length:
                raise ValueError(f"Field {field_name} must be at most {max_length} characters")

            # Pattern validation
            pattern = field_config.get("pattern")
            if pattern and not re.match(pattern, validated_value):
                label = field_config.get("label", field_name)
                description = field_config.get("description", "")
                raise ValueError(f"{label} format invalid. {description}. Provided: '{validated_value}'")

        # Numeric validations
        elif field_type in ["integer", "float"]:
            min_value = field_config.get("min_value")
            max_value = field_config.get("max_value")
            
            if min_value is not None and validated_value < min_value:
                raise ValueError(f"Field {field_name} must be at least {min_value}")
            if max_value is not None and validated_value > max_value:
                raise ValueError(f"Field {field_name} must be at most {max_value}")

        # Enum validation, on the converted value; a multiselect list item by item
        enum_values = field_config.get("enum")
        if enum_values:
            items = validated_value if field_type == "multiselect" and isinstance(validated_value, list) else [validated_value]
            if any(item not in enum_values for item in items):
                raise ValueError(f"Field {field_name} must be one of: {', '.join(str(v) for v in enum_values)}")

        return field_name, validated_value
