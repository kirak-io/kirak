# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import re
import decimal
from typing import Dict, Any, Iterable, List, Optional
from fastapi import HTTPException
from datetime import datetime, date
from graphql import (
    parse, OperationType, GraphQLSyntaxError,
    FieldNode, FragmentSpreadNode, InlineFragmentNode, FragmentDefinitionNode,
    OperationDefinitionNode,
    VariableNode, ObjectValueNode, ListValueNode,
    BooleanValueNode, NullValueNode, IntValueNode, FloatValueNode,
    StringValueNode, EnumValueNode,
)
from ..exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError, DatabaseError
from ..hook_fields import hook_written, snapshot, with_data, written_fields
from ..redact import payload_shape
from ..utils.db_conn import active_connection, check_hook_write, conn_ctx, lacks_transactions, transaction
from ..tenants import TenantLookup, forget_memberships
from ..utils.model_manager import ModelManager
from ..utils.serializer import ModelSerializer, datetime_text
from ..utils.query_builder import _field_type, coerce_filter_value, like_pattern, require_sortable
from ..access import AccessPolicyEngine
from .create import _create
from .update import _update
from .delete import _delete
from .destroy import _destroy
from .upsert import _upsert
from .restore import _restore
from .fetch import _fetch
from .search import _search

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_OPERATOR_MAP = {
    "eq": "=", "neq": "!=",
    "gt": ">", "gte": ">=",
    "lt": "<", "lte": "<=",
    "like": "LIKE", "ilike": "ILIKE",
    "in": "IN", "nin": "NOT IN",
    "is_null": None,  # handled specially
}


_MUTATION_PREFIXES = ("create", "update", "upsert", "delete", "destroy", "restore")

# Framework-managed columns present on every Kirak table but never declared in a
# model's "schema" block (validate_models_config rejects them there). They are
# always real, selectable, and filterable columns; deleted_at exists only when
# the model enables soft_delete.
_IMPLICIT_FIELDS = ("id", "created_at", "updated_at")
_AGG_FUNCS = {"sum", "avg", "min", "max"}

# Request bounds, all checked while the document is translated, before any
# SQL runs. Fragments are expanded each time they are spread, so the selection
# budget also bounds documents whose fragments spread each other many times.
_MAX_TOKENS = 20_000       # graphql-core stops parsing past this many tokens
_MAX_ROOT_FIELDS = 50      # root fields per document, aliases included; each runs its own query
_MAX_SELECTIONS = 1_000    # fields, fragment spreads and inline fragments visited per document
# Rows per root field on the admin GraphQL route, so a leaked admin key cannot pull a table in one call.
ADMIN_LIMIT_CAP = 200


def _queryable_fields(model_config: Dict) -> set:
    """Declared model fields plus the always-present framework columns.

    Used to validate GraphQL select / where / order_by / group_by targets so
    standard columns (id, created_at, ...) are first-class queryable fields
    rather than silently dropped.
    """
    names = set(model_config.get("schema", {}).keys())
    names.update(_IMPLICIT_FIELDS)
    if model_config.get("soft_delete"):
        names.add("deleted_at")
    return names


# ---------------------------------------------------------------------------
# Serialization utility
# ---------------------------------------------------------------------------

def make_json_serializable(obj):
    if isinstance(obj, decimal.Decimal):
        return float(obj)
    elif isinstance(obj, datetime):
        return datetime_text(obj)
    elif isinstance(obj, date):
        return obj.isoformat()
    elif isinstance(obj, str):
        if (obj.startswith('[') and obj.endswith(']')) or (obj.startswith('{') and obj.endswith('}')):
            try:
                import json
                return json.loads(obj)
            except Exception:
                return obj
        return obj
    elif isinstance(obj, dict):
        return {k: make_json_serializable(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [make_json_serializable(item) for item in obj]
    return obj


# ---------------------------------------------------------------------------
# Argument value extractor  (variables + proper type coercion)
# ---------------------------------------------------------------------------

def _extract_value(value_node, variables: Dict) -> Any:
    if isinstance(value_node, VariableNode):
        return variables.get(value_node.name.value)
    if isinstance(value_node, ObjectValueNode):
        return {f.name.value: _extract_value(f.value, variables) for f in value_node.fields}
    if isinstance(value_node, ListValueNode):
        return [_extract_value(v, variables) for v in value_node.values]
    if isinstance(value_node, BooleanValueNode):
        return value_node.value
    if isinstance(value_node, NullValueNode):
        return None
    if isinstance(value_node, IntValueNode):
        return int(value_node.value)
    if isinstance(value_node, FloatValueNode):
        return float(value_node.value)
    if isinstance(value_node, (StringValueNode, EnumValueNode)):
        return value_node.value
    if hasattr(value_node, 'value'):
        return value_node.value
    return str(value_node)


# ---------------------------------------------------------------------------
# Directive evaluator
# ---------------------------------------------------------------------------

def _should_include(node, variables: Dict) -> bool:
    for directive in (node.directives or []):
        name = directive.name.value
        if name not in ("skip", "include"):
            continue
        for arg in (directive.arguments or []):
            if arg.name.value == "if":
                condition = _extract_value(arg.value, variables)
                if isinstance(condition, bool):
                    if name == "skip" and condition:
                        return False
                    if name == "include" and not condition:
                        return False
    return True


# ---------------------------------------------------------------------------
# CamelCase -> snake_case  (for mutation model name resolution)
# ---------------------------------------------------------------------------

def _camel_to_snake(name: str) -> str:
    return re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower()


def _pascal(model_name: str) -> str:
    """"order_items" -> "OrderItems", "blogPost" -> "BlogPost": each "_"-part capitalised."""
    return "".join(part[:1].upper() + part[1:] for part in model_name.split("_"))


def mutation_root_name(operation: str, model_name: str) -> str:
    """The GraphQL mutation root field for an operation on a model: createOrderItems."""
    return f"{operation}{_pascal(model_name)}"


def _mutation_model(suffix: str, models: Dict[str, Any], slug_map: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The model a mutation root's suffix ("OrderItems") names. Matched against the real
    model names so camelCase and capitalised names resolve too; when two models give
    the same suffix, the snake_case reading wins, as it did before. Also resolves slugs."""
    snake = _camel_to_snake(suffix)
    if snake in models:
        return snake
    result = next((name for name in models if _pascal(name) == suffix), None)
    if result is not None:
        return result
    if not slug_map:
        return None
    if snake in slug_map:
        return slug_map[snake]
    return next((model_name for slug, model_name in slug_map.items() if _pascal(slug) == suffix), None)


def rate_limit_targets(models: Dict[str, Any], query: str, variables: Optional[Dict] = None) -> List[tuple]:
    """(model, operation) of each root field a document runs, once each, for the per-model rate
    limits of POST /graphql. The operation is the REST one the field counts against: fetch, or
    search with a search argument; an aggregate counts as search, the rule it is checked under;
    a mutation counts as its write. A name that matches no model, or a document that does not
    parse, counts nothing: the translation refuses it."""
    try:
        ast = parse(query or "", max_tokens=_MAX_TOKENS)
    except (GraphQLSyntaxError, RecursionError):
        return []
    query_def = next((d for d in ast.definitions if isinstance(d, OperationDefinitionNode)), None)
    if query_def is None:
        return []
    variables = variables or {}
    is_mutation = query_def.operation == OperationType.MUTATION
    slug_map = {cfg.get("slug"): name for name, cfg in models.items() if isinstance(cfg, dict) and cfg.get("slug")}
    targets: List[tuple] = []
    for selection in query_def.selection_set.selections:
        if not isinstance(selection, FieldNode) or not _should_include(selection, variables):
            continue
        target = (_mutation_target(selection, models, slug_map) if is_mutation
                  else _query_target(selection, models, slug_map, variables))
        if target is not None and target not in targets:
            targets.append(target)
    return targets


def _query_target(selection: FieldNode, models: Dict[str, Any], slug_map: Dict[str, str],
                  variables: Dict) -> Optional[tuple]:
    field_name = selection.name.value
    is_aggregate = field_name.endswith("_aggregate")
    model_name = field_name[: -len("_aggregate")] if is_aggregate else field_name
    model_name = model_name if model_name in models else slug_map.get(model_name)
    if model_name is None:
        return None
    if is_aggregate:
        return model_name, "search"
    search = next((_extract_value(a.value, variables) for a in selection.arguments or []
                   if a.name.value == "search"), None)
    return model_name, "search" if search else "fetch"


def _mutation_target(selection: FieldNode, models: Dict[str, Any], slug_map: Dict[str, str]) -> Optional[tuple]:
    field_name = selection.name.value
    for prefix in _MUTATION_PREFIXES:
        if field_name.startswith(prefix) and len(field_name) > len(prefix):
            model_name = _mutation_model(field_name[len(prefix):], models, slug_map)
            if model_name is not None:
                return model_name, prefix
    return None


def _is_internal(models: Dict[str, Any], model_name: str) -> bool:
    return bool((models.get(model_name) or {}).get("internal"))


# ---------------------------------------------------------------------------
# Shared WHERE clause builder  (tasks 5 & 6)
# ---------------------------------------------------------------------------

def _refuse_unknown_related_field(models: Dict, model_config: Dict, field_name: str, nested_name: str) -> None:
    """A field selected on a joined model must be declared there; the join would drop it."""
    rel_model = model_config["schema"][field_name].get("relationship", {}).get("model")
    rel_config = models.get(rel_model)
    if rel_config is not None and nested_name not in _queryable_fields(rel_config):
        raise ValidationError(f"Unknown field '{nested_name}' on '{rel_model}'")


def _refuse_unknown_order_fields(model_config: Dict, field_names: List[str]) -> None:
    unknown = [name for name in field_names if name not in _queryable_fields(model_config)]
    if unknown:
        raise ValidationError(f"Unknown orderBy field(s): {', '.join(unknown)}")


def _order_by_field(params: Dict) -> List[str]:
    order_by = params.get("order_by")
    return [str(order_by.get("field", ""))] if isinstance(order_by, dict) else []


# Arguments a query or aggregate takes besides its model's fields (the filters).
_QUERY_ARGS = ("limit", "offset", "orderBy", "order_by", "search", "or")
_AGGREGATE_ARGS = _QUERY_ARGS + ("groupBy", "group_by")
# Arguments of each mutation.
_MUTATION_ARGS = {
    "create": ("input",),
    "upsert": ("input", "where"),
    "update": ("input", "where"),
    "restore": ("input", "where"),
    "delete": ("ids", "where"),
    "destroy": ("ids", "where"),
}


def _unknown_argument(name: str, field: str, accepted: Iterable[str], filters: bool) -> ValidationError:
    """An argument Kirak does not know is refused: ignoring it (a misspelled filter, a
    where: on a query) would return or change rows the caller did not ask for."""
    accepted_text = ", ".join(accepted)
    if filters:
        accepted_text = f"a field of the model as a filter (title: \"x\"), or {accepted_text}"
    return ValidationError(f"Unknown argument '{name}' on '{field}'. It takes {accepted_text}.")


def _aggregate_operand(agg: Dict, model_config: Dict, dialect, qi) -> str:
    """What the aggregate is taken over: * for COUNT, else the field's column (MIN / MAX over an
    expression the database can order, see min_max_operand)."""
    if agg["field"] == "*":
        return "*"
    column = qi(agg["field"])
    if dialect is None or agg["func"] not in ("MIN", "MAX"):
        return column
    return dialect.min_max_operand(column, _field_type(model_config, agg["field"]))


def _aggregate_alias(agg: Dict, model_config: Dict, dialect, qi) -> str:
    """MIN / MAX return a value of the field itself (a datetime for a datetime field)."""
    if dialect is None or agg["func"] not in ("MIN", "MAX"):
        return qi(agg["alias"])
    return dialect.typed_alias(agg["alias"], _field_type(model_config, agg["field"]))


def _search_condition(
    model_config: Dict, role: str, search_term: str, dialect, param_index: int, table_alias: str = "",
) -> tuple:
    """The search: condition _search builds: the term in any searchable field the role may read.
    Returns (clause, params, next_param_index)."""
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    prefix = f"{table_alias}." if table_alias else ""
    readable = ModelManager.get_allowed_fields_for_role(model_config, role, "read")
    searchable = ModelManager.get_searchable_fields(model_config, readable)
    if not searchable:
        raise PermissionDenied(f"No searchable fields available for role {role}")
    conditions, values = [], []
    for field_name in searchable:
        column = f"{prefix}{qi(field_name)}"
        if dialect:
            conditions.append(dialect.ilike_condition(column, dialect.placeholder(param_index)))
        else:
            conditions.append(f"{column} LIKE %s")
        values.append(f"%{search_term}%")
        param_index += 1
    return f"({' OR '.join(conditions)})", values, param_index


def _build_where_clauses(
    where_filters: Dict,
    model_config: Dict,
    dialect,
    param_index: int,
    table_alias: str = "",
) -> tuple:
    """Returns (clauses, params, next_param_index). Handles operator dicts and plain equality."""
    clauses: List[str] = []
    params: List = []
    prefix = f"{table_alias}." if table_alias else ""
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'

    def ph(idx: int) -> str:
        return dialect.placeholder(idx) if dialect else "%s"

    queryable = _queryable_fields(model_config)
    for key, value in where_filters.items():
        if key not in queryable:
            continue
        qkey = f"{prefix}{qi(key)}"
        if isinstance(value, dict):
            for op_name, op_val in value.items():
                if op_name not in _OPERATOR_MAP and op_name != "is_null":
                    continue
                if op_name == "is_null":
                    clauses.append(f"{qkey} IS {'NULL' if op_val else 'NOT NULL'}")
                    continue
                op_val = coerce_filter_value(model_config, key, _OPERATOR_MAP[op_name], op_val)
                if op_name in ("in", "nin") and isinstance(op_val, list) and op_val:
                    sql_op = _OPERATOR_MAP[op_name]
                    phs = ", ".join(ph(param_index + i) for i in range(len(op_val)))
                    clauses.append(f"{qkey} {sql_op} ({phs})")
                    params.extend(op_val)
                    param_index += len(op_val)
                elif op_name in ("like", "ilike"):
                    if not dialect:
                        clauses.append(f"{qkey} LIKE %s")
                    elif op_name == "like":
                        clauses.append(dialect.like_condition(qkey, ph(param_index)))
                    else:
                        clauses.append(dialect.ilike_condition(qkey, ph(param_index)))
                    params.append(like_pattern(op_val))
                    param_index += 1
                else:
                    sql_op = _OPERATOR_MAP.get(op_name, "=")
                    clauses.append(f"{qkey} {sql_op} {ph(param_index)}")
                    params.append(op_val)
                    param_index += 1
        else:
            clauses.append(f"{qkey} = {ph(param_index)}")
            params.append(coerce_filter_value(model_config, key, "=", value))
            param_index += 1

    return clauses, params, param_index


# ---------------------------------------------------------------------------
# KirakGraphQLTranslator  (tasks 1-5, 9-11)
# ---------------------------------------------------------------------------

class KirakGraphQLTranslator:
    def __init__(self, models: dict, public_only: bool = False, admin_models: Optional[Iterable[str]] = None):
        self.models = models
        # POST /graphql sets public_only: like the REST routes, it does not reach
        # internal: true models from a root field. A relationship join into one
        # is still allowed. Python callers of kirak.graphql() reach every model, as they
        # do with kirak.fetch().
        self.public_only = public_only
        # The admin GraphQL route sets admin_models, the internal models its key's
        # admin:models scopes open: only those as root fields, queries only, no join into
        # another internal model, and at most ADMIN_LIMIT_CAP rows per root field.
        self.admin_models = frozenset(admin_models) if admin_models is not None else None
        self.variables: Dict = {}
        self.fragment_defs: Dict = {}
        self._selections_left = _MAX_SELECTIONS
        self._slug_to_name: Dict[str, str] = {
            cfg.get("slug"): name
            for name, cfg in models.items()
            if isinstance(cfg, dict) and cfg.get("slug")
        }

    def translate_to_operations(
        self, graphql_query: str, current_user: Dict, variables: Dict = None
    ) -> Dict:
        self.variables = variables or {}
        self._selections_left = _MAX_SELECTIONS
        try:
            ast = parse(graphql_query, max_tokens=_MAX_TOKENS)
        except RecursionError:
            raise ValidationError("GraphQL document is nested too deeply")

        # Collect all fragment definitions up front
        self.fragment_defs = {
            d.name.value: d
            for d in ast.definitions
            if isinstance(d, FragmentDefinitionNode)
        }

        # Find the operation definition -- fragments may appear before it in the document
        query_def = next(
            (d for d in ast.definitions if isinstance(d, OperationDefinitionNode)),
            ast.definitions[0],
        )
        # Detect mutation operation type
        is_mutation = getattr(query_def, 'operation', None) == OperationType.MUTATION
        if is_mutation and self.admin_models is not None:
            raise PermissionDenied("The admin GraphQL route runs queries only")

        root_fields = sum(isinstance(s, FieldNode) for s in query_def.selection_set.selections)
        if root_fields > _MAX_ROOT_FIELDS:
            raise ValidationError(
                f"GraphQL document has {root_fields} root fields; the limit is {_MAX_ROOT_FIELDS}"
            )

        operations = []
        for selection in query_def.selection_set.selections:
            if not isinstance(selection, FieldNode):
                continue
            if not _should_include(selection, self.variables):
                continue

            op = (
                self._build_mutation_operation(selection, current_user)
                if is_mutation
                else self._build_query_operation(selection, current_user)
            )
            if op:
                operations.append(op)

        return {"operations": operations, "is_mutation": is_mutation}

    # ---- Query operations ----

    def _build_query_operation(self, selection: FieldNode, current_user: dict) -> Optional[Dict]:
        field_name = selection.name.value
        # Honour alias for response key
        response_key = selection.alias.value if selection.alias else field_name

        if field_name in ("__schema", "__type"):
            raise PermissionDenied("GraphQL introspection is disabled")

        # Detect aggregate suffix
        is_aggregate = field_name.endswith("_aggregate")
        model_name = field_name[: -len("_aggregate")] if is_aggregate else field_name
        if model_name not in self.models and model_name in self._slug_to_name:
            model_name = self._slug_to_name[model_name]

        if model_name not in self.models or (self.public_only and _is_internal(self.models, model_name)):
            raise NotFoundError(f"Model '{model_name}' not found")
        if self.admin_models is not None and model_name not in self.admin_models:
            raise NotFoundError(f"Model '{model_name}' not found")

        role = current_user['role']

        if is_aggregate:
            # Aggregates have no REST equivalent and are checked under "search".
            if not self._has_model_access(model_name, "search", current_user):
                raise PermissionDenied(f"Access denied for '{model_name}'")
            params = self._build_aggregate_params(model_name, selection, role)
            if params.get("group_by"):
                # A list of groups has no default limit of its own (the model's max_limit).
                self._cap_admin_limit(params, default=ADMIN_LIMIT_CAP)
            return {
                "operation": "aggregate",
                "model": model_name,
                "response_key": response_key,
                "params": params,
            }

        # A plain query with
        # a search: argument delegates to _search (checked under "search"
        # rules); a term-less plain query delegates to _fetch (checked under
        # "fetch" rules) - this pre-check must match what
        # GraphQLQueryBuilder._execute_simple_query actually calls, or a
        # model with divergent fetch/search rules gets falsely rejected here
        # before ever reaching the correctly-scoped inner call (e.g. fetch
        # allows the owner, search is admin/system-only). Params are built before the
        # access check specifically so this reads the exact same
        # params["search"] truthiness _execute_simple_query itself branches
        # on, rather than a second, separately-computed "is search: present"
        # check that could disagree with it on an edge case like `search: ""`.
        params = self._build_operation_params(model_name, selection, role)
        self._cap_admin_limit(params)
        check_action = "search" if params.get("search") else "fetch"
        if not self._has_model_access(model_name, check_action, current_user):
            raise PermissionDenied(f"Access denied for '{model_name}'")

        return {
            "operation": "search",
            "model": model_name,
            "response_key": response_key,
            "params": params,
        }

    def _cap_admin_limit(self, params: Dict, default: Optional[int] = None) -> None:
        """On the admin route: refuse a limit above the cap; default an unlimited one."""
        if self.admin_models is None:
            return
        limit = params.get("limit")
        if limit is None:
            if default is not None:
                params["limit"] = default
            return
        if limit > ADMIN_LIMIT_CAP:
            raise ValidationError(f"limit is at most {ADMIN_LIMIT_CAP} on the admin GraphQL route", field="limit")

    def _joins_into_closed_model(self, model_config: Dict, field_name: str) -> bool:
        """On the admin route, a join into an internal model the key's scopes do not open."""
        if self.admin_models is None:
            return False
        rel_model = model_config["schema"][field_name].get("relationship", {}).get("model")
        return _is_internal(self.models, rel_model) and rel_model not in self.admin_models

    def _build_operation_params(self, model_name: str, field_node: FieldNode, role: str) -> Dict:
        model_config = self.models[model_name]
        params: Dict = {}

        if field_node.selection_set:
            select_fields: List[Dict] = []
            relationships: List[Dict] = []

            for sel in self._resolve_selections(field_node.selection_set.selections):
                if not isinstance(sel, FieldNode) or not _should_include(sel, self.variables):
                    continue
                entry = self._process_field_node(sel, role, model_config)
                if entry is None:
                    continue
                if "selections" in entry:
                    relationships.append(entry)
                    select_fields.append({"name": entry["name"], "alias": entry["alias"]})
                else:
                    select_fields.append(entry)

            if select_fields:
                params["select"] = select_fields
            if relationships:
                params["include"] = relationships

        if field_node.arguments:
            filters: Dict = {}
            for arg in field_node.arguments:
                arg_name = arg.name.value
                arg_value = _extract_value(arg.value, self.variables)

                # tasks 7 & 8: reserved pagination / sort args
                if arg_name == "limit":
                    params["limit"] = int(arg_value)
                elif arg_name == "offset":
                    params["offset"] = int(arg_value)
                elif arg_name in ("orderBy", "order_by"):
                    params["order_by"] = arg_value
                elif arg_name == "search":
                    # Free-text search, routes this query to _search
                    # instead of _fetch. Only meaningful when the model has at
                    # least one field marked "searchable" -- _search itself
                    # enforces that and raises PermissionDenied otherwise.
                    params["search"] = str(arg_value)
                elif arg_name == "or":
                    params["or"] = arg_value
                elif arg_name in _queryable_fields(model_config):
                    # Every model field is filterable
                    filters[arg_name] = arg_value
                else:
                    raise _unknown_argument(arg_name, field_node.name.value, _QUERY_ARGS, filters=True)

            if filters:
                params["where"] = filters

        # The relationship join builds its own WHERE and would drop the "or" list silently.
        if "or" in params and "include" in params:
            raise ValidationError("'or' cannot be combined with a relationship selection yet")

        ModelManager.require_readable(model_config, role, [*params.get("where", {}), *_order_by_field(params)])
        require_sortable(model_config, _order_by_field(params))
        _refuse_unknown_order_fields(model_config, _order_by_field(params))
        return params

    # Aggregate params builder
    def _build_aggregate_params(self, model_name: str, field_node: FieldNode, role: str) -> Dict:
        params: Dict = {"aggregates": []}
        model_config = self.models[model_name]
        queryable = _queryable_fields(model_config)

        if field_node.selection_set:
            for sel in self._resolve_selections(field_node.selection_set.selections):
                if not isinstance(sel, FieldNode) or not _should_include(sel, self.variables):
                    continue
                agg_name = sel.name.value
                if agg_name == "count":
                    params["aggregates"].append({"func": "COUNT", "field": "*", "alias": "count"})
                elif agg_name in _AGG_FUNCS and sel.selection_set:
                    for nested in self._resolve_selections(sel.selection_set.selections):
                        if isinstance(nested, FieldNode) and nested.name.value in queryable:
                            field = nested.name.value
                            params["aggregates"].append({
                                "func": agg_name.upper(),
                                "field": field,
                                "alias": f"{agg_name}_{field}",
                            })

        if field_node.arguments:
            filters: Dict = {}
            for arg in field_node.arguments:
                arg_name = arg.name.value
                arg_value = _extract_value(arg.value, self.variables)
                if arg_name == "limit":
                    params["limit"] = int(arg_value)
                elif arg_name == "offset":
                    params["offset"] = int(arg_value)
                elif arg_name in ("orderBy", "order_by"):
                    params["order_by"] = arg_value
                elif arg_name in ("groupBy", "group_by"):
                    cols = arg_value if isinstance(arg_value, list) else [arg_value]
                    unknown = [c for c in cols if c not in queryable]
                    if unknown:
                        raise ValidationError(
                            f"{arg_name} on '{field_node.name.value}' names unknown field(s): {', '.join(map(str, unknown))}"
                        )
                    params["group_by"] = cols
                elif arg_name == "search":
                    params["search"] = str(arg_value)
                elif arg_name in queryable:
                    filters[arg_name] = arg_value
                else:
                    raise _unknown_argument(arg_name, field_node.name.value, _AGGREGATE_ARGS, filters=True)
            if filters:
                params["where"] = filters

        ModelManager.require_readable(model_config, role, [
            *params.get("where", {}), *params.get("group_by", []), *_order_by_field(params),
            *(agg["field"] for agg in params["aggregates"]),
        ])
        require_sortable(model_config, _order_by_field(params))
        return params

    # ---- Mutation operations ----

    def _build_mutation_operation(self, selection: FieldNode, current_user: dict) -> Optional[Dict]:
        field_name = selection.name.value
        response_key = selection.alias.value if selection.alias else field_name

        mutation_op = None
        model_name = None
        for prefix in _MUTATION_PREFIXES:
            if field_name.startswith(prefix) and len(field_name) > len(prefix):
                candidate = _mutation_model(field_name[len(prefix):], self.models, self._slug_to_name)
                if candidate is not None:
                    mutation_op = prefix
                    model_name = candidate
                    break

        if mutation_op is None or model_name is None:
            raise ValidationError(f"Unknown mutation: '{field_name}'")
        if self.public_only and _is_internal(self.models, model_name):
            raise NotFoundError(f"Model '{model_name}' not found")
        if not self._has_model_access(model_name, mutation_op, current_user):
            raise PermissionDenied(f"Access denied for {mutation_op} on '{model_name}'")

        args: Dict = {
            arg.name.value: _extract_value(arg.value, self.variables)
            for arg in (selection.arguments or [])
        }
        for name in args:
            if name not in _MUTATION_ARGS[mutation_op]:
                raise _unknown_argument(name, field_name, _MUTATION_ARGS[mutation_op], filters=False)
        return_fields = self._collect_return_fields(selection, current_user['role'], model_name)

        return {
            "operation": mutation_op,
            "model": model_name,
            "response_key": response_key,
            "args": args,
            "return_fields": return_fields,
        }

    def _collect_return_fields(self, selection: FieldNode, role: str, model_name: str) -> List[str]:
        if not selection.selection_set:
            return []
        model_config = self.models.get(model_name, {})
        allowed_read = ModelManager.get_allowed_fields_for_role(model_config, role, "read")
        fields: List[str] = []
        for sel in self._resolve_selections(selection.selection_set.selections):
            if not isinstance(sel, FieldNode) or not _should_include(sel, self.variables):
                continue
            fname = sel.name.value
            if sel.selection_set:
                raise ValidationError(
                    f"'{fname} {{ ... }}': mutation results cannot select relationships"
                )
            if fname == "__typename":
                fields.append(fname)
            elif fname in model_config.get("schema", {}) and fname in allowed_read:
                fields.append(fname)
        return fields

    # ---- Fragment resolution ----

    def _resolve_selections(self, selections, spreading: frozenset = frozenset()) -> List[FieldNode]:
        resolved: List[FieldNode] = []
        for sel in selections:
            self._selections_left -= 1
            if self._selections_left < 0:
                raise ValidationError(
                    f"GraphQL document selects more than {_MAX_SELECTIONS} fields "
                    "(fragments count each time they are spread)"
                )
            if isinstance(sel, FieldNode):
                resolved.append(sel)
            elif isinstance(sel, FragmentSpreadNode):
                name = sel.name.value
                if name in spreading:
                    raise ValidationError(f"Fragment '{name}' spreads itself")
                frag = self.fragment_defs.get(name)
                if frag:
                    resolved.extend(self._resolve_selections(frag.selection_set.selections, spreading | {name}))
            elif isinstance(sel, InlineFragmentNode):
                resolved.extend(self._resolve_selections(sel.selection_set.selections, spreading))
        return resolved

    # ---- Field node processing  (tasks 2, 3, 10) ----

    def _process_field_node(
        self, selection: FieldNode, role: str, model_config: Dict
    ) -> Optional[Dict]:
        field_name = selection.name.value
        # Alias as response key
        alias = selection.alias.value if selection.alias else field_name

        if selection.arguments:
            raise ValidationError(
                f"'{field_name}' takes no arguments: filter with the query's own arguments"
            )

        # __typename meta-field
        if field_name == "__typename":
            return {"name": "__typename", "alias": alias}

        if field_name not in _queryable_fields(model_config):
            raise ValidationError(f"Unknown field '{field_name}'")

        # allowed_read already includes the implicit framework columns
        # (id, created_at, updated_at, deleted_at) via ModelManager.
        allowed_read = ModelManager.get_allowed_fields_for_role(model_config, role, "read")
        if field_name not in allowed_read:
            return None

        # Only declared fields can carry a relationship sub-selection; implicit
        # framework columns are always scalar. A join the admin route closes is dropped
        # like a refused one: the field comes back as its own value.
        if (selection.selection_set and field_name in model_config.get("schema", {})
                and not self._joins_into_closed_model(model_config, field_name)):
            nested_fields: List[Dict] = []
            for nested_sel in self._resolve_selections(selection.selection_set.selections):
                if isinstance(nested_sel, FieldNode) and _should_include(nested_sel, self.variables):
                    nname = nested_sel.name.value
                    if nested_sel.selection_set:
                        raise ValidationError(
                            f"'{field_name} {{ {nname} {{ ... }} }}': relationships join one level "
                            "deep; a joined model's fields cannot have sub-selections"
                        )
                    _refuse_unknown_related_field(self.models, model_config, field_name, nname)
                    nalias = nested_sel.alias.value if nested_sel.alias else nname
                    nested_fields.append({"name": nname, "alias": nalias})
            return {"name": field_name, "alias": alias, "selections": nested_fields}

        return {"name": field_name, "alias": alias}

    # ---- Access helpers ----

    def _has_model_access(self, model_name: str, operation: str, current_user: dict) -> bool:
        model_config = self.models.get(model_name, {})
        if not model_config.get("access"):
            return False
        allowed, _, _, _ = AccessPolicyEngine.check_and_get_rls(
            model_config, operation, current_user
        )
        return allowed


# ---------------------------------------------------------------------------
# _fetch / _search adapter
#
# GraphQL's plain field query delegates to the same _fetch/_search
# functions REST uses, translating between GraphQL's where/select/order_by
# shape and _fetch's/_search's flat query-dict shape. Field aliasing,
# __typename, and the JSON-looking-string auto-parse heuristic have no REST
# equivalent, so they stay here as post-processing on the returned rows.
# ---------------------------------------------------------------------------

_GRAPHQL_OP_TO_REST_SUFFIX = {
    "eq": "", "neq": "__ne",
    "gt": "__gt", "gte": "__gte",
    "lt": "__lt", "lte": "__lte",
    "like": "__like", "ilike": "__ilike",
    "in": "__in", "nin": "__not_in",
    # is_null has no fixed suffix -- it depends on the boolean value, handled below.
}


def _graphql_where_to_rest_query(where_filters: Dict, model_config: Dict) -> Dict:
    """Translate GraphQL's {field: value | {op: val}} where-filter shape into
    _fetch's/_search's flat {field[__suffix]: value} query-dict shape."""
    queryable = _queryable_fields(model_config)
    query: Dict[str, Any] = {}
    for key, value in where_filters.items():
        if key not in queryable:
            raise ValidationError(f"Unknown where filter: '{key}'")
        if isinstance(value, dict):
            for op_name, op_val in value.items():
                if op_name == "is_null":
                    suffix = "__is_null" if op_val else "__is_not_null"
                    query[f"{key}{suffix}"] = True
                elif op_name in _GRAPHQL_OP_TO_REST_SUFFIX:
                    query[f"{key}{_GRAPHQL_OP_TO_REST_SUFFIX[op_name]}"] = op_val
                else:
                    raise ValidationError(f"Unknown operator '{op_name}' on '{key}'")
        else:
            query[key] = value
    return query


def _graphql_or_to_rest(alternatives: Any, model_config: Dict) -> List[Dict]:
    """A query's "or" argument, [{filter}, ...], as the or_groups list the filter layer reads.
    Each item is converted like a where; the layer refuses an empty list or item."""
    if not isinstance(alternatives, list):
        raise ValidationError("'or' takes a list of filter objects")
    groups: List[Dict] = []
    for item in alternatives:
        if not isinstance(item, dict):
            raise ValidationError("Each 'or' item must be a filter object")
        if "or" in item:
            raise ValidationError("'or' cannot be nested inside 'or'")
        groups.append(_graphql_where_to_rest_query(item, model_config))
    return groups


def _mutation_where(where: Any, model_config: Dict, model_name: str) -> Dict:
    """A mutation's where as REST filters. Stricter than a query's: an unknown field or
    operator is refused, because dropping it would widen the write."""
    if not isinstance(where, dict):
        raise ValidationError("where must be an object")
    queryable = _queryable_fields(model_config)
    unknown = [k for k in where if k not in queryable]
    unknown += [
        f"{k}.{op}" for k, v in where.items() if k in queryable and isinstance(v, dict)
        for op in v if op not in _GRAPHQL_OP_TO_REST_SUFFIX and op != "is_null"
    ]
    if unknown:
        raise ValidationError(f"Unknown where filter(s) on '{model_name}': {', '.join(unknown)}")
    return _graphql_where_to_rest_query(where, model_config)


def _graphql_select_to_rest(select_fields: List) -> tuple:
    """Split a GraphQL select list into (rest_select_fields, alias_map,
    want_typename). __typename is never passed to _fetch/_search - it isn't a
    real column, so it's injected back in after the call returns."""
    rest_fields: List[str] = []
    alias_map: Dict[str, str] = {}
    want_typename = False
    for f in select_fields:
        name = f["name"] if isinstance(f, dict) else f
        alias = f["alias"] if isinstance(f, dict) else name
        if name == "__typename":
            want_typename = True
            continue
        rest_fields.append(name)
        if alias != name:
            alias_map[name] = alias
    return rest_fields, alias_map, want_typename


def _shape_rest_rows_for_graphql(
    rows: List[Dict], alias_map: Dict[str, str], want_typename: bool, model_name: str
) -> List[Dict]:
    """Rename aliased keys, inject __typename, and re-run the JSON-looking-
    string auto-parse heuristic existing GraphQL clients already depend on
    (make_json_serializable) - _fetch's own serialization doesn't do that, it
    only unwraps fields the schema explicitly marks "multiselect"."""
    shaped = []
    for row in rows:
        renamed = {alias_map.get(k, k): v for k, v in row.items()}
        if want_typename:
            renamed["__typename"] = model_name
        shaped.append({k: make_json_serializable(v) for k, v in renamed.items()})
    return shaped


# ---------------------------------------------------------------------------
# GraphQLQueryBuilder  (tasks 2, 6, 7, 8, 9, 10)
# ---------------------------------------------------------------------------

class GraphQLQueryBuilder:
    def __init__(self, kirak, current_user: dict):
        self.kirak = kirak
        self.current_user = current_user
        self.role = current_user['role']

    async def execute_graphql_query(self, model_name: str, params: Dict) -> Dict:
        try:
            model_config = ModelManager.get_model_config(self.kirak.models, model_name)
            if not model_config:
                raise NotFoundError(f"Model '{model_name}' not found")

            allowed_fields = ModelManager.get_allowed_fields_for_role(model_config, self.role, "read")
            select_fields = params.get("select", [])
            unauthorized = [
                f["name"] if isinstance(f, dict) else f
                for f in select_fields
                if (f["name"] if isinstance(f, dict) else f) not in ("__typename",)
                and (f["name"] if isinstance(f, dict) else f) not in allowed_fields
            ]
            if unauthorized:
                raise PermissionDenied(f"Access denied for fields: {', '.join(unauthorized)}")

            self.kirak.logger.debug(f"[GRAPHQL FETCH] Model: {model_name}, Params {payload_shape(params)}")

            if not params.get("include"):
                return await self._execute_simple_query(model_name, model_config, params)
            return await self._execute_join_query(model_name, model_config, params)

        except KirakException:
            raise
        except ValueError as e:
            raise ValidationError(str(e))
        except PermissionError as e:
            raise PermissionDenied(str(e))
        except Exception:
            self.kirak.logger.error("[GRAPHQL] query failed", exc_info=True)
            raise DatabaseError("search", model_name)

    async def _execute_simple_query(self, model_name: str, model_config: Dict, params: Dict) -> Dict:
        """Delegates to _fetch (or _search, when a search: argument was given).
        Translates GraphQL's
        where/select/order_by shape into _fetch's/_search's flat query-dict
        shape, then re-applies what has no REST equivalent (aliasing,
        __typename, the JSON-string auto-parse heuristic) as post-processing."""
        select_fields = params.get("select", [])
        rest_fields, alias_map, want_typename = _graphql_select_to_rest(select_fields)

        rest_params: Dict[str, Any] = {"where": _graphql_where_to_rest_query(params.get("where", {}), model_config)}
        if "or" in params:
            rest_params["or_groups"] = _graphql_or_to_rest(params["or"], model_config)
        if rest_fields:
            rest_params["select"] = rest_fields
        if params.get("limit") is not None:
            rest_params["limit"] = int(params["limit"])
        if params.get("offset") is not None:
            rest_params["offset"] = int(params["offset"])

        order_by = params.get("order_by")
        if isinstance(order_by, dict):
            ob_field = order_by.get("field", "")
            if ob_field:
                rest_params["order_by"] = ob_field
                rest_params["order"] = str(order_by.get("dir", "ASC")).upper()

        search_term = params.get("search")
        if search_term:
            rest_params["search"] = search_term
            rest_params = await self.kirak.run_hooks(model_name, "before_search", rest_params, self.current_user)
            result = await _search(self.kirak, model_name, rest_params, self.current_user, conn=active_connection())
            result = await self.kirak.run_hooks(model_name, "after_search", result, self.current_user)
        else:
            rest_params = await self.kirak.run_hooks(model_name, "before_fetch", rest_params, self.current_user)
            result = await _fetch(self.kirak, model_name, rest_params, self.current_user, conn=active_connection())
            result = await self.kirak.run_hooks(model_name, "after_fetch", result, self.current_user)

        rows = result.get("data") or []
        result["data"] = _shape_rest_rows_for_graphql(rows, alias_map, want_typename, model_name)
        result["message"] = "GraphQL query executed successfully"
        return result

    async def _execute_join_query(self, model_name: str, model_config: Dict, params: Dict) -> Dict:
        async with conn_ctx(self.kirak, active_connection()) as conn:
            async with conn.cursor() as cur:
                dialect = self.kirak.db.dialect if hasattr(self.kirak.db, 'dialect') else None
                builder = SQLJoinBuilder(model_config, self.kirak.models, self.role, dialect, self.current_user)
                sql_query, query_params, field_mapping = builder.build_query(params)

                self.kirak.logger.debug(f"[GRAPHQL] Join SQL: {sql_query} | params: {payload_shape(query_params)}")
                await cur.execute(sql_query, tuple(query_params))
                rows = await cur.fetchall()

                nested_rows = self._transform_to_nested_structure(rows, field_mapping, params["include"])
                return ModelSerializer.format_api_response(
                    data=nested_rows,
                    status=200,
                    message="GraphQL query executed successfully",
                )

    # Aggregate executor
    async def execute_aggregate_query(self, model_name: str, params: Dict) -> Dict:
        model_config = ModelManager.get_model_config(self.kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model '{model_name}' not found")

        async with conn_ctx(self.kirak, active_connection()) as conn:
            async with conn.cursor() as cur:
                table_name = model_config.get("table", model_name)
                dialect = self.kirak.db.dialect if hasattr(self.kirak.db, 'dialect') else None
                qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
                aggregates = params.get("aggregates", [])
                group_by = [
                    c for c in params.get("group_by", [])
                    if c in _queryable_fields(model_config)
                ]

                if not aggregates and not group_by:
                    return ModelSerializer.format_api_response(
                        data={}, status=200,
                        message="No aggregates requested",
                    )

                agg_parts = [
                    f"{agg['func']}({_aggregate_operand(agg, model_config, dialect, qi)}) AS "
                    f"{_aggregate_alias(agg, model_config, dialect, qi)}"
                    for agg in aggregates
                ]
                select_parts = [qi(c) for c in group_by] + agg_parts
                sql_query = f"SELECT {', '.join(select_parts)} FROM {qi(table_name)}"
                query_params: List = []
                param_index = 0
                where_clauses: List[str] = []

                where_filters = params.get("where", {})
                if where_filters:
                    extra, extra_params, param_index = _build_where_clauses(
                        where_filters, model_config, dialect, param_index
                    )
                    where_clauses.extend(extra)
                    query_params.extend(extra_params)

                search_term = str(params.get("search") or "").strip()
                if search_term:
                    clause, search_params, param_index = _search_condition(
                        model_config, self.role, search_term, dialect, param_index
                    )
                    where_clauses.append(clause)
                    query_params.extend(search_params)

                _, rls_fragment, rls_params, param_index = AccessPolicyEngine.check_and_get_rls(
                    model_config, "search", self.current_user, dialect, param_index
                )
                if rls_fragment:
                    where_clauses.append(f"({rls_fragment})")
                    query_params.extend(rls_params)

                if model_config.get("soft_delete", False):
                    where_clauses.append("deleted_at IS NULL")

                if where_clauses:
                    sql_query += " WHERE " + " AND ".join(where_clauses)

                if group_by:
                    sql_query += " GROUP BY " + ", ".join(qi(c) for c in group_by)

                    orderable = set(group_by) | {agg["alias"] for agg in aggregates}
                    order_by = params.get("order_by")
                    if isinstance(order_by, dict):
                        ob_field = order_by.get("field", "")
                        ob_dir = str(order_by.get("dir", "ASC")).upper()
                        if ob_field in orderable and ob_dir in ("ASC", "DESC"):
                            sql_query += f" ORDER BY {qi(ob_field)} {ob_dir}"

                    # One row per group: capped at the model's max_limit like a query, but with no
                    # default of 10, which would cut a legitimate list of groups short.
                    max_limit = model_config.get("max_limit", 1000)
                    limit = params.get("limit")
                    sql_query += f" LIMIT {max_limit if limit is None else min(int(limit), max_limit)}"
                    if params.get("offset") is not None:
                        sql_query += f" OFFSET {int(params['offset'])}"

                self.kirak.logger.debug(f"[GRAPHQL] Aggregate SQL: {sql_query} | params: {payload_shape(query_params)}")
                await cur.execute(sql_query, tuple(query_params))

                if group_by:
                    rows = await cur.fetchall()
                    data = [
                        {k: make_json_serializable(v) for k, v in r.items()}
                        for r in rows
                    ]
                else:
                    row = await cur.fetchone()
                    data = {k: make_json_serializable(v) for k, v in (row or {}).items()}

                return ModelSerializer.format_api_response(
                    data=data,
                    status=200,
                    message="GraphQL aggregate executed successfully",
                )

    def _transform_to_nested_structure(
        self, rows, field_mapping: Dict, includes: List
    ) -> List[Dict]:
        result: List[Dict] = []
        for row in rows:
            self.kirak.logger.debug(f"[GRAPHQL FETCH] Raw row: {row}")
            main_record: Dict = {}
            nested_records: Dict = {}

            for key, value in row.items():
                value = make_json_serializable(value)
                if "__" in key:
                    self._build_nested_structure(nested_records, key.split("__"), value)
                else:
                    main_record[key] = value

            for include in includes:
                field_name = include["name"] if isinstance(include, dict) else include
                if field_name in nested_records:
                    nd = nested_records[field_name]
                    main_record[field_name] = nd if self._has_non_null_values(nd) else None
                else:
                    self.kirak.logger.debug(
                        f"[GRAPHQL FETCH] Field '{field_name}' not in nested_records. "
                        f"Available: {list(nested_records.keys())}"
                    )

            result.append(main_record)
        return result

    def _build_nested_structure(self, nested_records: Dict, parts: List[str], value):
        if len(parts) == 2:
            rel_field, field = parts
            nested_records.setdefault(rel_field, {})[field] = value
        elif len(parts) > 2:
            rel_field = parts[0]
            nested_records.setdefault(rel_field, {})
            self._build_nested_structure(nested_records[rel_field], parts[1:], value)

    def _has_non_null_values(self, data) -> bool:
        if isinstance(data, dict):
            return any(
                self._has_non_null_values(v) if isinstance(v, dict) else v is not None
                for v in data.values()
            )
        return data is not None


# ---------------------------------------------------------------------------
# SQLJoinBuilder  (tasks 2, 6, 7, 8)
# ---------------------------------------------------------------------------

class SQLJoinBuilder:
    def __init__(self, model_config: Dict, all_models: Dict, user_role: str, dialect=None, current_user: Dict = None):
        self.model_config = model_config
        self.all_models = all_models
        self.user_role = user_role
        self.dialect = dialect
        self.current_user = current_user or {}
        self.join_counter = 0

    def build_query(self, params: Dict) -> tuple:
        table_name = self.model_config.get("table")
        main_alias = "main"
        qi = self.dialect.quote_identifier if self.dialect else lambda n: '"' + n.replace('"', '""') + '"'

        select_clauses: List[str] = []
        join_clauses: List[str] = []
        query_params: List = []
        field_mapping: Dict = {}
        param_index = 0

        # Alias-aware SELECT
        for f in params.get("select", []):
            name = f["name"] if isinstance(f, dict) else f
            alias = f["alias"] if isinstance(f, dict) else name
            if name == "__typename":
                # __typename literal
                select_clauses.append(f"'{table_name}' AS {qi(alias)}")
            else:
                col = f"{main_alias}.{qi(name)}"
                select_clauses.append(f"{col} AS {qi(alias)}" if alias != name else col)
            field_mapping[alias] = "main"

        for include in params.get("include", []):
            field_name = include["name"] if isinstance(include, dict) else include
            nested_selections = include.get("selections", []) if isinstance(include, dict) else []
            if field_name in self.model_config["schema"]:
                fc = self.model_config["schema"][field_name]
                if fc.get("foreign_key"):
                    param_index = self._add_relationship_join(
                        field_name, fc.get("relationship", {}), nested_selections,
                        main_alias, select_clauses, join_clauses, field_mapping,
                        query_params, param_index,
                    )

        # tasks 5 & 6: operator-aware WHERE with table alias
        where_clauses: List[str] = []
        where_filters = params.get("where", {})
        if where_filters:
            extra, extra_params, param_index = _build_where_clauses(
                where_filters, self.model_config, self.dialect, param_index, table_alias=main_alias
            )
            where_clauses.extend(extra)
            query_params.extend(extra_params)

        # The same rule _execute_simple_query applies: search with a term, else fetch.
        search_term = str(params.get("search") or "").strip()
        operation = "search" if search_term else "fetch"
        if search_term:
            clause, search_params, param_index = _search_condition(
                self.model_config, self.user_role, search_term, self.dialect, param_index, table_alias=main_alias
            )
            where_clauses.append(clause)
            query_params.extend(search_params)

        if self.current_user:
            allowed, rls_fragment, rls_params, param_index = AccessPolicyEngine.check_and_get_rls(
                self.model_config, operation, self.current_user, self.dialect, param_index,
                column_prefix=f"{main_alias}.",
            )
            if not allowed:
                # No row condition comes with a refusal; going on would read every row.
                raise PermissionDenied(f"Role {self.user_role} not authorized to {operation}")
            if rls_fragment:
                where_clauses.append(f"({rls_fragment})")
                query_params.extend(rls_params)

        if self.model_config.get("soft_delete", False):
            where_clauses.append(f"{main_alias}.deleted_at IS NULL")

        select_clause = ", ".join(select_clauses) if select_clauses else f"{main_alias}.*"
        sql_query = f"SELECT {select_clause} FROM {qi(table_name)} {main_alias}"

        for join in join_clauses:
            sql_query += f" {join}"

        if where_clauses:
            sql_query += f" WHERE {' AND '.join(where_clauses)}"

        # ORDER BY
        order_by = params.get("order_by")
        if isinstance(order_by, dict):
            ob_field = order_by.get("field", "")
            ob_dir = order_by.get("dir", "ASC").upper()
            if ob_field in _queryable_fields(self.model_config) and ob_dir in ("ASC", "DESC"):
                sql_query += f" ORDER BY {main_alias}.{qi(ob_field)} {ob_dir}"

        # LIMIT / OFFSET, capped like _fetch / _search
        max_limit = self.model_config.get("max_limit", 1000)
        limit = int(params["limit"]) if params.get("limit") is not None else 10
        sql_query += f" LIMIT {min(limit, max_limit)}"
        if params.get("offset") is not None:
            sql_query += f" OFFSET {int(params['offset'])}"

        return sql_query, query_params, field_mapping

    def _add_relationship_join(
        self, field_name: str, rel_info: Dict, nested_selections: List,
        parent_alias: str, select_clauses: List[str], join_clauses: List[str],
        field_mapping: Dict, query_params: List, param_index: int, alias_prefix: str = "",
    ) -> int:
        rel_model = rel_info.get("model")
        rel_field = rel_info.get("foreign_key", "id")

        if rel_model not in self.all_models:
            return param_index

        qi = self.dialect.quote_identifier if self.dialect else lambda n: '"' + n.replace('"', '""') + '"'
        rel_config = self.all_models[rel_model]
        rel_table = rel_config.get("table", rel_model)
        rel_alias = f"rel_{self.join_counter}"
        self.join_counter += 1

        actual_field = field_name.split("__")[-1] if "__" in field_name else field_name
        join_on = f"{parent_alias}.{qi(actual_field)} = {rel_alias}.{qi(rel_field)}"

        # access.fields (below) only gates which columns of the related model
        # are visible - it says nothing about which of its ROWS the role may read. Without
        # also checking the related model's own "fetch" rule, a public/shared read rule on
        # this model let every caller read every row of whatever it points at (e.g. another
        # user's email through a comment's owner_id), regardless of that model's RLS. A
        # related model with no rule for this role (or no access block at all) is a safe-deny:
        # skip the relationship entirely, same as a field access.fields drops silently.
        if self.current_user:
            allowed, rls_fragment, rls_params, param_index = AccessPolicyEngine.check_and_get_rls(
                rel_config, "fetch", self.current_user, self.dialect, param_index,
                column_prefix=f"{rel_alias}.",
            )
            if not allowed:
                return param_index
            if rls_fragment:
                # In the join's ON, not the main WHERE: this is a LEFT JOIN, so a related
                # row that fails the condition still leaves the parent row in the result,
                # just with every joined column NULL - not a dropped parent row.
                join_on = f"{join_on} AND ({rls_fragment})"
                query_params.extend(rls_params)

        # In the ON as well: the parent row stays, with every joined column NULL
        if rel_config.get("soft_delete", False):
            join_on = f"{join_on} AND {rel_alias}.deleted_at IS NULL"

        join_clauses.append(f"LEFT JOIN {qi(rel_table)} {rel_alias} ON {join_on}")

        current_prefix = f"{alias_prefix}{field_name}" if alias_prefix else field_name
        allowed_fields = ModelManager.get_allowed_fields_for_role(rel_config, self.user_role, "read")

        for selection in nested_selections:
            name = selection["name"] if isinstance(selection, dict) else selection
            alias = selection.get("alias", name) if isinstance(selection, dict) else name

            if name in allowed_fields:
                col_alias = f"{current_prefix}__{alias}"
                select_clauses.append(f"{rel_alias}.{qi(name)} AS {qi(col_alias)}")
                field_mapping[col_alias] = current_prefix
            elif isinstance(selection, dict) and selection.get("selections"):
                if name in rel_config["schema"]:
                    nested_fc = rel_config["schema"][name]
                    if nested_fc.get("foreign_key"):
                        param_index = self._add_relationship_join(
                            name, nested_fc.get("relationship", {}), selection["selections"],
                            rel_alias, select_clauses, join_clauses, field_mapping,
                            query_params, param_index, f"{current_prefix}__",
                        )

        return param_index


# ---------------------------------------------------------------------------
# MutationExecutor
# ---------------------------------------------------------------------------

class MutationExecutor:
    def __init__(self, kirak, current_user: dict, conn=None):
        self.kirak = kirak
        self.current_user = current_user
        self.role = current_user['role']
        # When set, every root field of the mutation shares this connection /
        # transaction so they all commit or all roll back together.
        self.conn = conn

    async def execute(
        self, operation: str, model_name: str, args: Dict, return_fields: List[str]
    ) -> Dict:
        if operation == "create":
            return await self._do_create(model_name, args, return_fields)
        if operation == "update":
            return await self._do_update(model_name, args, return_fields)
        if operation == "upsert":
            return await self._do_upsert(model_name, args, return_fields)
        if operation == "delete":
            return await self._do_delete(model_name, args)
        if operation == "destroy":
            return await self._do_destroy(model_name, args)
        if operation == "restore":
            return await self._do_restore(model_name, args)
        raise ValidationError(f"Unknown mutation: '{operation}'")

    async def _before_write(self, model_name: str, operation: str, payload: Dict):
        """The before-hooks of a write, and the fields they set: those pass the caller's write
        rules, as over REST (kirak.core.hook_fields)."""
        payload = with_data(payload)
        before = snapshot(payload)
        payload = await self.kirak.run_hooks(model_name, "before_" + operation, payload, self.current_user)
        return payload, written_fields(before, payload)

    async def _do_create(self, model_name: str, args: Dict, return_fields: List[str]) -> Dict:
        input_data = args.get("input", {})
        payload = {"data": input_data}
        payload, written = await self._before_write(model_name, "create", payload)
        with hook_written(written):
            result = await _create(self.kirak, model_name, payload, self.current_user, conn=self.conn)
            await self._refresh_memberships(model_name, "create")
        result = await self.kirak.run_hooks(model_name, "after_create", result, self.current_user)
        created_id = result.get("data", {}).get("id") if result.get("status") == "success" else None
        if created_id and return_fields:
            return await self._fetch_by_id(model_name, created_id, return_fields)
        return result

    async def _do_update(self, model_name: str, args: Dict, return_fields: List[str]) -> Dict:
        input_data = args.get("input", {})
        payload = {"data": input_data, "where": self._where(model_name, args)}
        payload, written = await self._before_write(model_name, "update", payload)
        with hook_written(written):
            result = await _update(self.kirak, model_name, payload, self.current_user, conn=self.conn)
            await self._refresh_memberships(model_name, "update")
        result = await self.kirak.run_hooks(model_name, "after_update", result, self.current_user)
        if result.get("status") == "success" and return_fields:
            updated_id = result.get("data", {}).get("id")
            if updated_id:
                first_id = updated_id[0] if isinstance(updated_id, list) else updated_id
                return await self._fetch_by_id(model_name, first_id, return_fields)
        return result

    async def _do_upsert(self, model_name: str, args: Dict, return_fields: List[str]) -> Dict:
        input_data = args.get("input", {})
        payload = {"where": self._where(model_name, args), "data": input_data}
        payload, written = await self._before_write(model_name, "upsert", payload)
        with hook_written(written):
            result = await _upsert(self.kirak, model_name, payload, self.current_user, conn=self.conn)
            await self._refresh_memberships(model_name, "upsert")
        result = await self.kirak.run_hooks(model_name, "after_upsert", result, self.current_user)
        record_id = result.get("data", {}).get("id") if result.get("status") == "success" else None
        if record_id and return_fields:
            return await self._fetch_by_id(model_name, record_id, return_fields)
        return result

    async def _do_delete(self, model_name: str, args: Dict) -> Dict:
        payload = {"where": self._delete_where(model_name, args)}
        payload = await self.kirak.run_hooks(model_name, "before_delete", payload, self.current_user)
        result = await _delete(self.kirak, model_name, payload, self.current_user, conn=self.conn)
        await self._refresh_memberships(model_name, "delete")
        return await self.kirak.run_hooks(model_name, "after_delete", result, self.current_user)

    async def _do_destroy(self, model_name: str, args: Dict) -> Dict:
        payload = {"where": self._delete_where(model_name, args)}
        payload = await self.kirak.run_hooks(model_name, "before_destroy", payload, self.current_user)
        result = await _destroy(self.kirak, model_name, payload, self.current_user, conn=self.conn)
        await self._refresh_memberships(model_name, "destroy")
        return await self.kirak.run_hooks(model_name, "after_destroy", result, self.current_user)

    async def _do_restore(self, model_name: str, args: Dict) -> Dict:
        input_data = args.get("input", {})
        payload = {"data": input_data, "where": self._where(model_name, args)}
        payload = await self.kirak.run_hooks(model_name, "before_restore", payload, self.current_user)
        result = await _restore(self.kirak, model_name, payload, self.current_user, conn=self.conn)
        await self._refresh_memberships(model_name, "restore")
        return await self.kirak.run_hooks(model_name, "after_restore", result, self.current_user)

    async def _refresh_memberships(self, model_name: str, operation: str) -> None:
        """After a write that can change memberships, look the caller's up again for the rest of
        this request: the field's read-back and later root fields. Inside the mutation's
        transaction the lookup reads its uncommitted rows; a rollback discards the list with the
        request. The request's cached lists are cleared too."""
        lookup = getattr(self.kirak, "tenant_lookup", None)
        if not isinstance(lookup, TenantLookup) or not lookup.watches(model_name, operation):
            return
        await forget_memberships()
        if not lookup.applies_to(self.current_user):
            return
        memberships = await lookup.load(self.current_user["user_id"], model_name)
        self.current_user = {**self.current_user, "tenant_memberships": memberships}

    def _delete_where(self, model_name: str, args: Dict) -> Dict:
        """A delete's ids argument as an id__in filter (run in chunks), else its where."""
        ids = args.get("ids")
        if ids is None:
            return self._where(model_name, args)
        return {"id__in": ids if isinstance(ids, list) else [ids]}

    def _where(self, model_name: str, args: Dict) -> Dict:
        model_config = ModelManager.get_model_config(self.kirak.models, model_name)
        if not model_config:
            raise NotFoundError(f"Model '{model_name}' not found")
        return _mutation_where(args.get("where") or {}, model_config, model_name)

    async def _fetch_by_id(
        self, model_name: str, record_id: Any, return_fields: List[str]
    ) -> Dict:
        try:
            model_config = ModelManager.get_model_config(self.kirak.models, model_name)
            if not model_config:
                raise NotFoundError(f"Model '{model_name}' not found")

            table_name = model_config.get("table", model_name)
            dialect = self.kirak.db.dialect if hasattr(self.kirak.db, 'dialect') else None
            qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
            ph = dialect.placeholder(0) if dialect else "%s"

            allowed_fields = ModelManager.get_allowed_fields_for_role(model_config, self.role, "read")
            fields = [f for f in return_fields if f != "__typename" and f in allowed_fields]
            fields_select = ", ".join(qi(f) for f in fields) if fields else qi("id")

            allowed, rls_fragment, rls_params, _ = AccessPolicyEngine.check_and_get_rls(
                model_config, "search", self.current_user, dialect, 1
            )
            if not allowed:
                # No "search" rule for this role at all is not "no row condition" -- it is
                # no read access, full stop. Without this, a role that may update
                # or create a model but not read it got the row back anyway: allowed_fields
                # above still filters which COLUMNS come back, but nothing filtered ROWS.
                return ModelSerializer.format_api_response(
                    data=None, status=200,
                    message="Mutation executed, no read access to return fields",
                )

            where_parts = [f"{qi('id')} = {ph}"]
            query_params: List[Any] = [record_id]

            if rls_fragment:
                where_parts.append(f"({rls_fragment})")
                query_params.extend(rls_params)

            if model_config.get("soft_delete"):
                where_parts.append("deleted_at IS NULL")

            sql = f"SELECT {fields_select} FROM {qi(table_name)} WHERE {' AND '.join(where_parts)}"
            # Read on the mutation's own connection so it sees rows written by
            # earlier root fields that are not yet committed.
            async with conn_ctx(self.kirak, self.conn) as conn:
                async with conn.cursor() as cur:
                    await cur.execute(sql, tuple(query_params))
                    row = await cur.fetchone()
                    if row:
                        record = {k: make_json_serializable(v) for k, v in row.items()}
                        if "__typename" in return_fields:
                            record["__typename"] = model_name
                        return ModelSerializer.format_api_response(
                            data=record, status=200,
                            message="Mutation executed successfully",
                        )
            return ModelSerializer.format_api_response(
                data=None, status=200,
                message="Mutation executed, record not found",
            )
        except Exception:
            self.kirak.logger.error(
                f"Failed to fetch record after mutation on '{model_name}'", exc_info=True
            )
            if self.conn is not None:
                raise
            return ModelSerializer.format_api_response(
                data=None, status=200,
                message="Mutation executed, return fetch failed",
            )


# ---------------------------------------------------------------------------
# Top-level operation handlers
# ---------------------------------------------------------------------------

async def _run_operations(kirak, translation: Dict, current_user: Any, conn) -> Dict:
    """Execute every root field of a translated GraphQL document.

    `conn` is the shared mutation connection (set only for mutations); it is
    threaded into every mutation root field so they share one transaction.
    Any operation failure raises, which unwinds the caller's `transaction()` block
    and rolls the transaction back.
    """
    results: Dict = {}
    executor = MutationExecutor(kirak, current_user, conn=conn)

    for operation in translation["operations"]:
        op_type = operation["operation"]
        response_key = operation.get("response_key", operation.get("model", "result"))

        # Aggregation
        if op_type == "aggregate":
            qb = GraphQLQueryBuilder(kirak, current_user)
            result = await qb.execute_aggregate_query(operation["model"], operation["params"])
            if result.get("status") != "success":
                raise KirakException(
                    result.get("message") or "GraphQL operation failed",
                    code="VALIDATION_ERROR", status_code=400,
                )
            results[response_key] = result.get("data")

        # Mutations -- share the injected connection / transaction
        elif op_type in _MUTATION_PREFIXES:
            result = await executor.execute(
                op_type, operation["model"], operation["args"], operation["return_fields"]
            )
            if result.get("status") != "success":
                raise KirakException(
                    result.get("message") or "GraphQL operation failed",
                    code="VALIDATION_ERROR", status_code=400,
                )
            results[response_key] = result.get("data")

        # regular search -- execute_graphql_query raises on any failure now
        else:
            result = await _graphql_fetch(kirak, operation["model"], operation["params"], current_user)
            results[response_key] = result.get("data", [])

    return results


def _needs_shared_transaction(translation: Dict) -> bool:
    """Several mutation root fields, or a call inside a transaction() block."""
    if active_connection() is not None:
        return True
    mutations = [op for op in translation["operations"] if op["operation"] in _MUTATION_PREFIXES]
    return len(mutations) > 1


async def _graphql(kirak, model_name: str, params: Any, current_user: Any = None) -> Dict[str, Any]:
    try:
        kirak.logger.debug(f"[GRAPHQL] Params {payload_shape(params)}")
        if not isinstance(params, dict):
            params = {}

        query = params.get("query", "")
        # Extract and forward variables
        variables = params.get("variables") or {}

        if not query:
            raise ValidationError("GraphQL query is required")

        translator = KirakGraphQLTranslator(
            kirak.models, public_only=bool(params.get("public_only")), admin_models=params.get("admin_models"),
        )
        translation = translator.translate_to_operations(query, current_user, variables)
        kirak.logger.debug(f"[GRAPHQL] Translated operations: {translation}")

        # A mutation document may carry several root fields. Run them all inside
        # ONE transaction so a later failure rolls back the earlier writes; inside a
        # transaction() block they join it. transaction() flushes the cache
        # invalidations the writes queued on its connection after the commit.
        # A single root field outside a block runs as a REST write does, so its
        # after_* hooks run after its own commit. Queries never open a transaction.
        if translation.get("is_mutation") and _needs_shared_transaction(translation):
            if lacks_transactions(getattr(kirak.db, "dialect", None)):
                raise ValidationError(
                    "This database has no transactions, so a GraphQL mutation can "
                    "have only one root field here: send each write as its own mutation"
                )
            async with transaction(kirak.db) as _conn:
                results = await _run_operations(kirak, translation, current_user, conn=_conn)
        else:
            if translation.get("is_mutation"):
                check_hook_write()
            results = await _run_operations(kirak, translation, current_user, conn=None)

        return ModelSerializer.format_api_response(
            data=results, status=200, message="GraphQL executed successfully"
        )

    except (HTTPException, KirakException):
        raise
    except GraphQLSyntaxError as e:
        raise ValidationError(f"Invalid GraphQL syntax: {e.message}")
    except Exception:
        kirak.logger.error("[GRAPHQL] Execution failed", exc_info=True)
        raise KirakException(
            "GraphQL execution failed", code="INTERNAL_ERROR", status_code=500
        )


async def _graphql_fetch(
    kirak, model_name: str, params: dict = None, current_user: Any = None
) -> Dict[str, Any]:
    qb = GraphQLQueryBuilder(kirak, current_user)
    return await qb.execute_graphql_query(model_name, params or {})
