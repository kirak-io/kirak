# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import copy
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

# These columns exist on every Kirak table but are never declared in the model
# schema block (validate_models_config rejects them there). They are always
# real, readable DB columns. "id" is also required as a filterable field so
# that delete/update WHERE clauses can target specific records.
_IMPLICIT_READ_FIELDS = ["id", "created_at", "updated_at"]


# Text field types search matches with LIKE; searchable on any other type is ignored.
SEARCHABLE_TYPES = ("string", "text", "email")


class ModelManager:
    @staticmethod
    def resolve_model_name(models: Dict, model_name: str) -> Optional[str]:
        """The key in models that model_name names, singular or plural; None if there is none."""
        if model_name in models:
            return model_name
        if model_name.endswith('s') and model_name[:-1] in models:
            return model_name[:-1]
        if model_name + 's' in models:
            return model_name + 's'
        return None

    @staticmethod
    def get_model_config(models: Dict, model_name: str) -> Dict:
        """Get model config with flexible naming (singular/plural)"""
        key = ModelManager.resolve_model_name(models, model_name)
        return models[key] if key is not None else None

    @staticmethod
    def get_allowed_fields_for_role(model_config: Dict, role: str, permission_type: str = "read") -> List[str]:
        """Return the list of field names the role may read or write.

        When an access.fields block is present each field's read/write array
        is checked; fields absent from access.fields are unrestricted.

        When no access.fields block exists all model fields are returned
        (dev / open-access mode -- assumes the access block guards the
        operation-level permission already).
        """
        from ..access import AccessPolicyEngine

        fields = model_config.get("schema", {})

        # access.fields block present -> use field-level security
        restricted = AccessPolicyEngine._get_allowed_fields(model_config, role, permission_type)
        if restricted is not None:
            if permission_type == "write":
                return [
                    f for f in restricted
                    if not fields.get(f, {}).get("auto_increment")
                    and not fields.get(f, {}).get("primary_key")
                ]
            return ModelManager._with_implicit_read_fields(restricted, model_config)

        # No access.fields block -> all model fields are accessible
        all_fields = list(fields.keys())
        if permission_type == "write":
            return [
                f for f in all_fields
                if not fields.get(f, {}).get("auto_increment")
                and not fields.get(f, {}).get("primary_key")
            ]
        return ModelManager._with_implicit_read_fields(all_fields, model_config)

    @staticmethod
    def writable_fields(model_config: Dict, role: str) -> List[str]:
        """The fields a create, update or upsert may write: the role's own (access.fields), plus
        the model fields this operation's before-hooks set (kirak.core.hook_fields)."""
        from ..hook_fields import hook_written_fields

        allowed = ModelManager.get_allowed_fields_for_role(model_config, role, "write")
        fields = model_config.get("schema", {})
        from_hooks = [
            f for f in sorted(hook_written_fields())
            if f in fields and f not in allowed
            and not fields[f].get("auto_increment") and not fields[f].get("primary_key")
        ]
        return allowed + from_hooks

    @staticmethod
    def write_error(model_config: Dict, field_name: str) -> Optional[str]:
        """The message a write is refused with when it sends this field and the role may not write it
        (access.fields.<field>.write_error); None when the field is skipped instead."""
        return model_config.get("access", {}).get("fields", {}).get(field_name, {}).get("write_error")

    @staticmethod
    def require_readable(model_config: Dict, role: str, field_names: Iterable[str]) -> None:
        """Refuse a filter, sort, grouping or aggregate on a field the role cannot read:
        the rows it selects reveal the field's values (score__gt=4, score__gt=5, ...).

        Names that are not fields of the model are left to the caller.
        """
        schema = model_config.get("schema", {})
        readable = ModelManager.get_allowed_fields_for_role(model_config, role, "read")
        denied = sorted({n for n in field_names if n in schema and n not in readable})
        if denied:
            from ..exceptions import PermissionDenied
            raise PermissionDenied(f"Access denied for fields: {', '.join(denied)}")

    @staticmethod
    def _with_implicit_read_fields(field_names: List[str], model_config: Dict = None) -> List[str]:
        """Prepend framework-managed columns that are readable but never declared
        in the model schema. See _IMPLICIT_READ_FIELDS.

        deleted_at is included when soft_delete is enabled so callers can
        inspect or filter on it when needed (e.g. restore operations)."""
        implicit = list(_IMPLICIT_READ_FIELDS)
        if model_config and model_config.get("soft_delete"):
            implicit.append("deleted_at")
        prefix = [f for f in implicit if f not in field_names]
        return prefix + list(field_names)

    @staticmethod
    def add_system_fields(model_config: Dict, data: Dict, action: str = "create") -> Dict:
        """Add system-managed fields based on model defaults"""
        fields = model_config.get("schema", {})
        current_time = datetime.now(timezone.utc)
        
        if action == "update":
            # Always set updated_at -- MySQL relies on ON UPDATE CURRENT_TIMESTAMP
            # but PostgreSQL has no equivalent server-side trigger, so the
            # application must set it explicitly on every update.
            data["updated_at"] = current_time
            return data
        
        for field_name, field_config in fields.items():
            if field_name in data:
                continue
            
            default_value = field_config.get("default")
            
            if default_value is not None:
                if default_value == "CURRENT_TIMESTAMP":
                    data[field_name] = current_time
                elif default_value == "NULL":
                    continue  # Let database handle NULL
                else:
                    # A copy: a {} or [] default must not be shared between records.
                    data[field_name] = copy.deepcopy(default_value)
            
            # Handle on_update timestamps
            if action in ["update", "create"] and field_config.get("on_update") == "CURRENT_TIMESTAMP":
                data[field_name] = current_time
        
        return data

    @staticmethod
    def get_searchable_fields(model_config: Dict, allowed_fields: list) -> list:
        """Extract searchable fields that user can read"""
        fields = model_config.get("schema", {})
        searchable_fields = []
        
        for field_name in allowed_fields:
            field_config = fields.get(field_name, {})
            
            # Only include searchable text fields
            if (field_config.get("searchable", False) and
                field_config.get("type", "string") in SEARCHABLE_TYPES):
                searchable_fields.append(field_name)
        
        return searchable_fields