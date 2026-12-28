# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tenant scoping on writes: which tenant a new row gets, and that its relationships stay in it.
For every caller but system, on a model with a "tenant" key (system writes what it sends).

    create    tenant in data          must be one of the create rule's tenants, else 403
              else from the parents   the rows its relationship fields point at (one read per field)
              else the default        the caller's is_default membership, else their only tenant, else 400
    update    a relationship field set to a row of tenant P: the update reaches rows of P only

A parent that does not exist and one outside the caller's tenants get the same 400, so the answer
does not tell whether a row exists in another tenant.

The tenant table ("tenant": {"self": true, ...}) is the tenant itself: a user's create also writes
their membership, and a destroy deletes the destroyed tenants' memberships, both on the write's own
connection, so no membership hooks run.
"""
import logging
from typing import Any, Dict, List, Optional, Tuple

from ..access import AccessPolicyEngine
from ..access_levels import SYSTEM_ROLE
from ..builtin_models import TENANT_MEMBERS_MODEL
from ..exceptions import PermissionDenied, ValidationError
from .db_conn import conn_ctx
from .ids import is_uuid_id, new_id
from .model_manager import ModelManager
from .query_builder import build_insert_query

_logger = logging.getLogger(__name__)

# A relationship value no row of the target model has.
_MISSING = object()


def is_tenant_table(model_config: dict) -> bool:
    """Whether the model is the tenant table ("tenant": {"self": true, ...})."""
    return isinstance(model_config.get("tenant"), dict)


def refuse_tenant_change(model_config: dict, operation: str, current_user: dict, data: dict) -> None:
    """A row's tenant is set when it is created: only system may move a row to another tenant."""
    scope = AccessPolicyEngine.tenant_scope(model_config, operation, current_user)
    if scope is not None and scope[0] in data:
        raise ValidationError(f"'{scope[0]}' cannot be changed: it is the row's tenant", field=scope[0])


async def resolve_create_tenants(kirak, conn, model_name: str, model_config: dict, current_user: dict,
                                 records: List[Dict[str, Any]]) -> List[bool]:
    """Set the tenant column of each record a create inserts, or raise for the first record that
    cannot have one. Returns, per record, whether Core chose the tenant (the caller named none and
    no parent gave one). Records are left as they are for system, on a model without "tenant", and
    on the tenant table, whose rows are tenants."""
    scope = AccessPolicyEngine.tenant_scope(model_config, "create", current_user)
    if scope is None or is_tenant_table(model_config):
        return [False] * len(records)
    column, tenants = scope
    if not tenants:
        raise PermissionDenied(f"Cannot create {model_name}: you are in no tenant that allows it")
    parents = await _parent_tenants(kirak, conn, model_config, records)
    chosen = []
    for record, record_parents in zip(records, parents):
        record[column], was_chosen = _record_tenant(model_name, model_config, column, tenants, current_user,
                                                    record, record_parents)
        chosen.append(was_chosen)
    return chosen


async def update_tenant_pin(kirak, conn, model_config: dict, current_user: dict,
                            data: Dict[str, Any]) -> Optional[Tuple[str, Any]]:
    """(tenant column, tenant) the rows of an update must be in when data points a relationship
    field at a row of a tenant model: the row and its parent stay in one tenant. None when data sets
    no such field, and for callers Core does not limit to tenants."""
    scope = AccessPolicyEngine.tenant_scope(model_config, "update", current_user)
    if scope is None:
        return None
    parents = (await _parent_tenants(kirak, conn, model_config, [data]))[0]
    if not parents:
        return None
    return scope[0], _parents_tenant(model_config, current_user, data, parents)


def creator_membership(model_config: dict, current_user: dict) -> Optional[Dict[str, Any]]:
    """The membership a create of a tenant gives its creator, without its tenant_id: None for
    system, a caller without a user_id, and any other model. The user id is the caller's, never
    the data's; it is the default tenant when the caller has no default yet."""
    if not is_tenant_table(model_config) or current_user.get("role") == SYSTEM_ROLE:
        return None
    if current_user.get("user_id") is None:
        return None
    memberships = current_user.get("tenant_memberships") or []
    return {
        "user_id": current_user["user_id"],
        "role": model_config["tenant"]["creator_role"],
        "is_default": not any(membership.get("is_default") for membership in memberships),
    }


def membership_insert(kirak, membership: Dict[str, Any], tenant_id: Any = None) -> Tuple[str, tuple]:
    """The INSERT of a creator's membership, for the batch() that inserts the tenant on a database
    without transactions. tenant_id is the tenant's id when Python generated it (a uuid tenant
    table); else the INSERT takes the id the tenant's INSERT generated just before it."""
    config = kirak.models[TENANT_MEMBERS_MODEL]
    dialect = kirak.db.dialect
    qi = dialect.quote_identifier
    row = ModelManager.add_system_fields(config, dict(membership), action="create")
    if is_uuid_id(config):
        row = {"id": new_id(config), **row}
    table = config.get("table", TENANT_MEMBERS_MODEL)
    if tenant_id is not None:
        row["tenant_id"] = tenant_id
        return build_insert_query(table, list(row), dialect), tuple(row.values())
    placeholders = ", ".join(dialect.placeholder(i) for i in range(len(row)))
    columns = ", ".join(qi(column) for column in row)
    sql = (f"INSERT INTO {qi(table)} ({columns}, {qi('tenant_id')}) "
           f"VALUES ({placeholders}, {dialect.last_insert_id()})")
    return sql, tuple(row.values())


def deletes_memberships(kirak, model_config: dict) -> bool:
    """Whether a destroy of this model also deletes memberships: it is the tenant table."""
    return is_tenant_table(model_config) and TENANT_MEMBERS_MODEL in kirak.models


def memberships_delete(kirak, table_name: str, where_clause: str) -> str:
    """The DELETE of the memberships of the tenants a destroy of the tenant table removes: those
    where_clause selects, with the destroy's own parameters, so it runs before the destroy's
    DELETE."""
    qi = kirak.db.dialect.quote_identifier
    members = kirak.models[TENANT_MEMBERS_MODEL].get("table", TENANT_MEMBERS_MODEL)
    return (f"DELETE FROM {qi(members)} WHERE {qi('tenant_id')} IN "
            f"(SELECT {qi('id')} FROM {qi(table_name)} WHERE {where_clause})")


def _record_tenant(model_name: str, model_config: dict, column: str, tenants: List[Any], current_user: dict,
                   record: Dict[str, Any], parents: Dict[str, Any]) -> Tuple[Any, bool]:
    """One record's tenant, and whether Core chose it."""
    allowed = {str(tenant) for tenant in tenants}
    named = record.get(column)
    if named is not None and str(named) not in allowed:
        raise PermissionDenied(f"Cannot create {model_name} in tenant '{named}': restricted by access policy")
    if parents:
        parent = _parents_tenant(model_config, current_user, record, parents)
        if named is not None and str(named) != str(parent):
            raise ValidationError(
                f"{', '.join(sorted(parents))} must point at rows of tenant '{named}', the row's '{column}'",
                field=column)
        if str(parent) not in allowed:
            raise PermissionDenied(f"Cannot create {model_name} in tenant '{parent}': restricted by access policy")
        return parent, False
    if named is not None:
        return named, False
    return _default_tenant(column, tenants, current_user), True


def _parents_tenant(model_config: dict, current_user: dict, data: Dict[str, Any], parents: Dict[str, Any]) -> Any:
    """The one tenant of a row's parents (field -> the parent's tenant). A parent that is missing or
    outside the caller's tenants gets the same 400; parents in different tenants get a 400."""
    visible = {str(membership["tenant_id"]) for membership in current_user.get("tenant_memberships") or []}
    for field in sorted(parents):
        tenant = parents[field]
        if tenant is _MISSING or str(tenant) not in visible:
            label = model_config.get("schema", {}).get(field, {}).get("label", field)
            raise ValidationError(f"Validation failed for {label}: no record '{data[field]}' in your tenants",
                                  field=field)
    found = {str(tenant): tenant for tenant in parents.values()}
    if len(found) > 1:
        raise ValidationError(f"{', '.join(sorted(parents))} point at rows of different tenants")
    return next(iter(found.values()))


def _default_tenant(column: str, tenants: List[Any], current_user: dict) -> Any:
    """The tenant of a create that names none: the caller's default membership when the rule
    covers it, else the rule's only tenant. Several default memberships count as none."""
    defaults = [membership["tenant_id"] for membership in current_user.get("tenant_memberships") or []
                if membership.get("is_default")]
    if len(defaults) > 1:
        _logger.warning("User %s has %d default tenant memberships; none is used as the default",
                        current_user.get("user_id"), len(defaults))
        defaults = []
    if defaults and str(defaults[0]) in {str(tenant) for tenant in tenants}:
        return defaults[0]
    if len(tenants) == 1:
        return tenants[0]
    raise ValidationError(f"Name the tenant of the new row: '{column}' is required", field=column)


def _tenant_relationships(models: dict, model_config: dict) -> List[Tuple[str, str, str, str]]:
    """(field, target table, target key, target tenant column) of each relationship field that
    points at a tenant model, the row's own tenant column left out."""
    own = AccessPolicyEngine._tenant_column(model_config)
    found = []
    for field, config in model_config.get("schema", {}).items():
        relationship = config.get("relationship")
        if field == own or not relationship:
            continue
        target = models.get(relationship["model"])
        column = AccessPolicyEngine._tenant_column(target) if target else None
        if column is None:
            continue
        found.append((field, target.get("table", relationship["model"]), relationship["foreign_key"], column))
    return found


async def _parent_tenants(kirak, conn, model_config: dict, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per record: field -> the tenant of the row it points at (_MISSING when there is none), for
    each relationship field to a tenant model the record sets to a value."""
    found: List[Dict[str, Any]] = [{} for _ in records]
    for field, table, key, column in _tenant_relationships(kirak.models, model_config):
        values = list({str(r[field]): r[field] for r in records if r.get(field) is not None}.values())
        if not values:
            continue
        tenants = await _read_tenants(kirak, conn, table, key, column, values)
        for record, record_found in zip(records, found):
            if record.get(field) is not None:
                record_found[field] = tenants.get(str(record[field]), _MISSING)
    return found


async def _read_tenants(kirak, conn, table: str, key: str, column: str, values: List[Any]) -> Dict[str, Any]:
    """str(key value) -> tenant, of the rows of table whose key is one of values. Read as system:
    the caller may not see the row, which is what the check is for."""
    dialect = kirak.db.dialect
    qi = dialect.quote_identifier
    step = dialect.max_params or len(values)
    tenants: Dict[str, Any] = {}
    async with conn_ctx(kirak, conn) as conn:
        async with conn.cursor() as cur:
            for start in range(0, len(values), step):
                part = values[start:start + step]
                placeholders = ", ".join(dialect.placeholder(i) for i in range(len(part)))
                await cur.execute(f"SELECT {qi(key)} AS kirak_key, {qi(column)} AS kirak_tenant FROM {qi(table)} "
                                  f"WHERE {qi(key)} IN ({placeholders})", tuple(part))
                for row in await cur.fetchall():
                    tenants[str(row["kirak_key"])] = row["kirak_tenant"]
    return tenants
