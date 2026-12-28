"""Tests for kirak/core/operations/graphql.py"""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from graphql import parse as _gql_parse

from kirak.core.exceptions import ValidationError, PermissionDenied, NotFoundError
from kirak.core.operations.graphql import GraphQLQueryBuilder, KirakGraphQLTranslator, MutationExecutor


def _parse_field(name: str):
    """Parse the first field node from a minimal query."""
    doc = _gql_parse(f"{{ {name} }}")
    return doc.definitions[0].selection_set.selections[0]

# ---------------------------------------------------------------------------
# Shared test data
# ---------------------------------------------------------------------------

_MODELS = {
    "users": {
        "table": "users",
        "soft_delete": False,
        "access": {
            "search": [{"role": "admin"}],
            "fetch":  [{"role": "admin"}, {"role": "user"}],
            "fields": {
                "email": {"read": ["admin", "user"]},
                "role":  {"read": ["admin"]},
            },
        },
        "schema": {
            "id":    {"type": "integer", "primary_key": True},
            "email": {"type": "string"},
            "role":  {"type": "string"},
        },
    },
    "posts": {
        "table": "posts",
        "soft_delete": True,
        "access": {
            # GraphQL's term-less
            # plain queries check "fetch" rules (via _fetch), not "search"
            # rules - "fetch" mirrors "search" here so this fixture grants
            # the same access to both.
            "search": [{"role": "admin"}, {"role": "user"}],
            "fetch":  [{"role": "admin"}, {"role": "user"}],
            "fields": {
                "title":   {"read": ["admin", "user"]},
                "content": {"read": ["admin"]},
            },
        },
        "schema": {
            "id":      {"type": "integer", "primary_key": True},
            "title":   {"type": "string"},
            "content": {"type": "string"},
        },
    },
}

_ADMIN = {"id": 1, "role": "admin", "token": "admin-tok"}
_USER  = {"id": 2, "role": "user",  "token": "user-tok"}


def _make_mock_kirak(rows=None, dialect_name="mysql"):
    """Build a minimal kirak facade mock for GraphQLQueryBuilder tests."""
    rows = rows or []

    dialect = MagicMock()
    dialect.name = dialect_name
    dialect.placeholder.side_effect = lambda i: "%s" if dialect_name == "mysql" else f"${i + 1}"
    if dialect_name == "mysql":
        dialect.quote_identifier.side_effect = lambda n: "`" + n + "`"
    else:
        dialect.quote_identifier.side_effect = lambda n: '"' + n + '"'

    cursor = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=rows)
    cursor.fetchone = AsyncMock(return_value=None)
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)

    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor)
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)

    db = MagicMock()
    db.dialect = dialect
    db.acquire = MagicMock(return_value=conn)

    kirak = MagicMock()
    kirak.db = db
    kirak.models = _MODELS
    kirak.logger = MagicMock()
    kirak.run_hooks = AsyncMock(side_effect=lambda model, hook_type, payload, user: payload)

    return kirak


# ---------------------------------------------------------------------------
# KirakGraphQLTranslator.__init__
# ---------------------------------------------------------------------------


class TestKirakGraphQLTranslatorInit:
    def test_stores_models_reference(self):
        t = KirakGraphQLTranslator(_MODELS)
        assert t.models is _MODELS

    def test_two_instances_are_independent(self):
        m1 = {"a": {"fields": {}, "access": {}}}
        m2 = {"b": {"fields": {}, "access": {}}}
        t1 = KirakGraphQLTranslator(m1)
        t2 = KirakGraphQLTranslator(m2)
        assert t1.models is m1
        assert t2.models is m2

    def test_slug_to_name_map_built_from_slugs(self):
        models = {
            "blog_posts": {"slug": "articles", "schema": {}, "access": {}},
            "users": {"schema": {}, "access": {}},
        }
        t = KirakGraphQLTranslator(models)
        assert t._slug_to_name == {"articles": "blog_posts"}

    def test_query_root_resolves_slug_to_model(self):
        models = {
            "blog_posts": {
                "slug": "articles",
                "schema": {"title": {"type": "string"}},
                "access": {"fetch": [{"role": "user"}]},
            }
        }
        t = KirakGraphQLTranslator(models)
        op = t._build_query_operation(
            _parse_field("articles"),
            {"id": 1, "role": "user", "token": "t"},
        )
        assert op["model"] == "blog_posts"

    def test_mutation_root_resolves_slug_to_model(self):
        models = {
            "blog_posts": {
                "slug": "articles",
                "schema": {"title": {"type": "string", "required": True}},
                "access": {"create": [{"role": "user"}]},
            }
        }
        t = KirakGraphQLTranslator(models)
        op = t._build_mutation_operation(
            _parse_field("createArticles"),
            {"id": 1, "role": "user", "token": "t"},
        )
        assert op["model"] == "blog_posts"


# ---------------------------------------------------------------------------
# _has_model_access -- delegates to AccessPolicyEngine (covers A.11 fix)
# ---------------------------------------------------------------------------


class TestHasModelAccess:
    def _t(self):
        return KirakGraphQLTranslator(_MODELS)

    def test_admin_can_search_admin_only_model(self):
        assert self._t()._has_model_access("users", "search", _ADMIN) is True

    def test_user_denied_search_on_admin_only_model(self):
        assert self._t()._has_model_access("users", "search", _USER) is False

    def test_user_can_search_shared_model(self):
        assert self._t()._has_model_access("posts", "search", _USER) is True

    def test_model_with_no_access_block_is_always_denied(self):
        # No access block = no policy = denied regardless of role
        t = KirakGraphQLTranslator({"open": {"fields": {}}})
        assert t._has_model_access("open", "search", _ADMIN) is False

    def test_admin_can_search_shared_model(self):
        assert self._t()._has_model_access("posts", "search", _ADMIN) is True


# ---------------------------------------------------------------------------
# Field-level read access (via ModelManager.get_allowed_fields_for_role + access.fields)
# ---------------------------------------------------------------------------


class TestHasFieldReadAccess:
    def _allowed(self, field_name: str, read_list: list, role: str) -> bool:
        from kirak.core.utils.model_manager import ModelManager
        model_config = {
            "schema": {field_name: {"type": "string"}},
            "access": {"fields": {field_name: {"read": read_list}}},
        }
        return field_name in ModelManager.get_allowed_fields_for_role(model_config, role, "read")

    def test_admin_reads_admin_only_field(self):
        assert self._allowed("salary", ["admin"], "admin") is True

    def test_user_cannot_read_admin_only_field(self):
        assert self._allowed("salary", ["admin"], "user") is False

    def test_field_with_empty_read_list_denies_all(self):
        assert self._allowed("ssn", [], "admin") is False

    def test_both_roles_can_read_shared_field(self):
        assert self._allowed("phone", ["admin", "user"], "user") is True
        assert self._allowed("phone", ["admin", "user"], "admin") is True

    def test_implicit_primary_key_is_always_readable(self):
        # id is framework-managed and never declared in the schema, but must be
        # selectable and usable in WHERE clauses regardless of field-level rules.
        from kirak.core.utils.model_manager import ModelManager
        model_config = {
            "schema": {"salary": {"type": "integer"}},
            "access": {"fields": {"salary": {"read": ["admin"]}}},
        }
        read = ModelManager.get_allowed_fields_for_role(model_config, "user", "read")
        assert read[0] == "id"
        write = ModelManager.get_allowed_fields_for_role(model_config, "admin", "write")
        assert "id" not in write

    def test_implicit_id_not_duplicated_when_declared(self):
        from kirak.core.utils.model_manager import ModelManager
        model_config = {"schema": {"id": {"type": "integer"}, "name": {"type": "string"}}}
        read = ModelManager.get_allowed_fields_for_role(model_config, "user", "read")
        assert read.count("id") == 1


# ---------------------------------------------------------------------------
# translate_to_operations
# ---------------------------------------------------------------------------


class TestTranslateToOperations:
    def _t(self):
        return KirakGraphQLTranslator(_MODELS)

    def test_valid_query_returns_search_operation(self):
        result = self._t().translate_to_operations("{ posts { id title } }", _ADMIN)
        ops = result["operations"]
        assert len(ops) == 1
        assert ops[0]["model"] == "posts"
        assert ops[0]["operation"] == "search"

    def test_unknown_model_raises_not_found(self):
        with pytest.raises(NotFoundError) as exc:
            self._t().translate_to_operations("{ no_model { id } }", _ADMIN)
        assert exc.value.status_code == 404

    def test_term_less_query_now_checked_under_fetch_not_search(self):
        """users' access.fetch grants both admin and user (search is
        admin-only) - a term-less query is scoped by fetch, so this must succeed for _USER,
        not raise: checking "search" for every plain query would falsely
        reject a legitimate term-less fetch."""
        result = self._t().translate_to_operations("{ users { id } }", _USER)
        assert result["operations"][0]["model"] == "users"

    def test_search_arg_denied_raises_permission_denied(self):
        """users' access.search is admin-only - a query using search: is
        scoped by search rules, so _USER is correctly denied here even though
        the term-less form (above) is allowed."""
        with pytest.raises(PermissionDenied) as exc:
            self._t().translate_to_operations('{ users(search: "x") { id } }', _USER)
        assert exc.value.status_code == 403

    def test_admin_can_query_restricted_model(self):
        result = self._t().translate_to_operations("{ users { id email } }", _ADMIN)
        assert result["operations"][0]["model"] == "users"


# ---------------------------------------------------------------------------
# GraphQLQueryBuilder._execute_simple_query (covers A.2 fix + soft-delete filter)
# ---------------------------------------------------------------------------


class TestGraphQLQueryBuilderSimpleQuery:
    async def test_empty_table_returns_success_with_empty_list(self):
        kirak = _make_mock_kirak(rows=[])
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        result = await builder._execute_simple_query(
            "posts", _MODELS["posts"], {"select": ["id", "title"]}
        )
        assert result["status"] == "success"
        assert result["data"] == []

    async def test_rows_are_returned_in_data(self):
        rows = [{"id": 1, "title": "Hello World"}]
        kirak = _make_mock_kirak(rows=rows)
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        result = await builder._execute_simple_query(
            "posts", _MODELS["posts"], {"select": ["id", "title"]}
        )
        assert result["status"] == "success"
        assert result["data"][0]["title"] == "Hello World"

    async def test_soft_delete_filter_added_for_soft_delete_model(self):
        kirak = _make_mock_kirak()
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query("posts", _MODELS["posts"], {})
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "deleted_at IS NULL" in sql

    async def test_no_soft_delete_filter_for_non_soft_delete_model(self):
        kirak = _make_mock_kirak()
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query("users", _MODELS["users"], {})
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "deleted_at IS NULL" not in sql

    async def test_where_filter_adds_placeholder_and_param(self):
        kirak = _make_mock_kirak()
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query(
            "posts", _MODELS["posts"], {"where": {"id": 42}}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql, params = cursor.execute.call_args[0]
        assert "WHERE" in sql
        assert 42 in params

    async def test_postgres_uses_dollar_sign_placeholders(self):
        kirak = _make_mock_kirak(dialect_name="postgres")
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query(
            "posts", _MODELS["posts"], {"where": {"id": 5}}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "$1" in sql

    async def test_mysql_uses_percent_s_placeholder(self):
        kirak = _make_mock_kirak(dialect_name="mysql")
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query(
            "posts", _MODELS["posts"], {"where": {"id": 5}}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "%s" in sql

    async def test_select_from_correct_table(self):
        kirak = _make_mock_kirak()
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query("posts", _MODELS["posts"], {})
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "posts" in sql


# ---------------------------------------------------------------------------
# Standard framework columns are selectable and filterable in GraphQL
# ---------------------------------------------------------------------------


class TestStandardFieldsInGraphQL:
    def _t(self):
        return KirakGraphQLTranslator(_MODELS)

    def test_select_keeps_standard_fields(self):
        ops = self._t().translate_to_operations(
            "{ posts { id created_at updated_at deleted_at title } }", _ADMIN
        )["operations"]
        selected = {f["name"] for f in ops[0]["params"]["select"]}
        assert {"id", "created_at", "updated_at", "deleted_at", "title"} <= selected

    def test_where_filter_on_created_at_is_kept(self):
        ops = self._t().translate_to_operations(
            '{ posts(created_at: {gte: "2026-01-01"}) { id } }', _ADMIN
        )["operations"]
        assert ops[0]["params"]["where"] == {"created_at": {"gte": "2026-01-01"}}

    def test_deleted_at_not_filterable_when_not_soft_delete(self):
        # users has soft_delete: False -> no deleted_at column, so it is an unknown argument
        with pytest.raises(ValidationError, match="Unknown argument 'deleted_at' on 'users'"):
            self._t().translate_to_operations('{ users(deleted_at: {is_null: true}) { id } }', _ADMIN)

    async def test_where_on_created_at_reaches_sql(self):
        kirak = _make_mock_kirak()
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query(
            "posts", _MODELS["posts"], {"where": {"created_at": {"gte": "2026-01-01"}}}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql, params = cursor.execute.call_args[0]
        assert "created_at" in sql and ">=" in sql
        assert datetime(2026, 1, 1) in params


# ---------------------------------------------------------------------------
# Aggregate group_by
# ---------------------------------------------------------------------------


class TestUnreadableFieldArguments:
    """Content is admin-only, so a user may not filter, sort, group or aggregate on it."""

    @pytest.mark.parametrize("query", [
        '{ posts(content: "x") { id } }',
        '{ posts(content: {gt: "m"}) { id title } }',
        '{ posts(order_by: {field: "content", dir: "DESC"}) { id } }',
        '{ posts_aggregate(content: "x") { count } }',
        '{ posts_aggregate(group_by: "content") { count } }',
        '{ posts_aggregate { max { content } } }',
    ])
    def test_user_is_refused(self, query):
        with pytest.raises(PermissionDenied, match="content"):
            KirakGraphQLTranslator(_MODELS).translate_to_operations(query, _USER)

    def test_admin_may_filter_on_it(self):
        ops = KirakGraphQLTranslator(_MODELS).translate_to_operations('{ posts(content: "x") { id } }', _ADMIN)
        assert ops["operations"][0]["params"]["where"] == {"content": "x"}

    def test_readable_field_is_allowed(self):
        ops = KirakGraphQLTranslator(_MODELS).translate_to_operations('{ posts(title: "x") { id } }', _USER)
        assert ops["operations"][0]["params"]["where"] == {"title": "x"}


class TestAggregateGroupBy:
    def _t(self):
        return KirakGraphQLTranslator(_MODELS)

    def test_group_by_arg_is_parsed(self):
        ops = self._t().translate_to_operations(
            '{ posts_aggregate(group_by: "title") { title count } }', _ADMIN
        )["operations"]
        assert ops[0]["operation"] == "aggregate"
        assert ops[0]["params"]["group_by"] == ["title"]

    def test_group_by_an_unknown_column_is_refused(self):
        with pytest.raises(ValidationError, match="unknown field.*bogus"):
            self._t().translate_to_operations('{ posts_aggregate(group_by: ["title", "bogus"]) { count } }', _ADMIN)

    async def test_group_by_builds_group_by_sql_and_returns_list(self):
        rows = [{"title": "a", "count": 3}, {"title": "b", "count": 1}]
        kirak = _make_mock_kirak(rows=rows)
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        result = await builder.execute_aggregate_query(
            "posts", {"aggregates": [{"func": "COUNT", "field": "*", "alias": "count"}],
                      "group_by": ["title"]}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "GROUP BY `title`" in sql
        assert "SELECT `title`, COUNT(*) AS `count`" in sql
        assert isinstance(result["data"], list)
        assert result["data"][0]["title"] == "a"

    @pytest.mark.parametrize("limit, max_limit, expected", [
        (None, None, "LIMIT 1000"),   # No limit used to mean every group
        (None, 50, "LIMIT 50"),
        (20, 50, "LIMIT 20"),
        (5000, 50, "LIMIT 50"),
    ])
    async def test_grouped_rows_are_capped_at_max_limit(self, limit, max_limit, expected, monkeypatch):
        kirak = _make_mock_kirak(rows=[])
        if max_limit is not None:
            monkeypatch.setitem(kirak.models["posts"], "max_limit", max_limit)
        params = {"aggregates": [{"func": "COUNT", "field": "*", "alias": "count"}], "group_by": ["title"]}
        if limit is not None:
            params["limit"] = limit
        await GraphQLQueryBuilder(kirak, _ADMIN).execute_aggregate_query("posts", params)
        sql = kirak.db.acquire.return_value.cursor.return_value.execute.call_args[0][0]
        assert sql.endswith(expected)

    async def test_plain_aggregate_still_returns_single_object(self):
        kirak = _make_mock_kirak()
        cursor = kirak.db.acquire.return_value.cursor.return_value
        cursor.fetchone = AsyncMock(return_value={"count": 7})
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        result = await builder.execute_aggregate_query(
            "posts", {"aggregates": [{"func": "COUNT", "field": "*", "alias": "count"}]}
        )
        assert result["data"] == {"count": 7}


# ---------------------------------------------------------------------------
# RLS WHERE injection (row-level security applied inside GraphQL queries)
# ---------------------------------------------------------------------------

_MODELS_RLS = {
    "docs": {
        "table": "docs",
        "schema": {
            "owner_id": {"type": "integer"},
            "body":     {"type": "string"},
        },
        "access": {
            # "fetch" mirrors "search" - see the comment on _MODELS["posts"] above.
            "search": [
                {"role": "admin"},
                {"role": "user", "condition": "owner_id = {user_id}"},
            ],
            "fetch": [
                {"role": "admin"},
                {"role": "user", "condition": "owner_id = {user_id}"},
            ],
        },
    }
}

_USER_42 = {"id": 42, "user_id": 42, "role": "user", "token": "user-tok"}


def _make_rls_kirak(rows=None):
    kirak = _make_mock_kirak(rows=rows or [])
    kirak.models = _MODELS_RLS
    return kirak


class TestRLSInjectionSimpleQuery:
    async def test_user_role_injects_rls_where(self):
        kirak = _make_rls_kirak()
        builder = GraphQLQueryBuilder(kirak, _USER_42)
        await builder._execute_simple_query("docs", _MODELS_RLS["docs"], {})
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql, params = cursor.execute.call_args[0]
        assert "owner_id" in sql
        assert 42 in params

    async def test_admin_role_no_rls_where(self):
        kirak = _make_rls_kirak()
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder._execute_simple_query("docs", _MODELS_RLS["docs"], {})
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql, params = cursor.execute.call_args[0]
        assert "WHERE" not in sql

    async def test_rls_combined_with_user_where_filter(self):
        kirak = _make_rls_kirak()
        builder = GraphQLQueryBuilder(kirak, _USER_42)
        await builder._execute_simple_query(
            "docs", _MODELS_RLS["docs"], {"where": {"body": "hello"}}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql, params = cursor.execute.call_args[0]
        assert "body" in sql
        assert "owner_id" in sql
        assert "hello" in params
        assert 42 in params

    async def test_postgres_rls_uses_sequential_placeholders(self):
        kirak = _make_rls_kirak()
        kirak.db.dialect.name = "postgres"
        kirak.db.dialect.placeholder.side_effect = lambda i: f"${i + 1}"
        builder = GraphQLQueryBuilder(kirak, _USER_42)
        await builder._execute_simple_query(
            "docs", _MODELS_RLS["docs"], {"where": {"body": "hello"}}
        )
        cursor = kirak.db.acquire.return_value.cursor.return_value
        sql = cursor.execute.call_args[0][0]
        assert "$1" in sql
        assert "$2" in sql


class TestRLSInjectionAggregateQuery:
    async def test_user_role_injects_rls_in_aggregate(self):
        kirak = _make_rls_kirak()
        cursor = kirak.db.acquire.return_value.cursor.return_value
        cursor.fetchone = AsyncMock(return_value={"count": 3})
        builder = GraphQLQueryBuilder(kirak, _USER_42)
        await builder.execute_aggregate_query(
            "docs", {"aggregates": [{"func": "COUNT", "field": "*", "alias": "count"}]}
        )
        sql, params = cursor.execute.call_args[0]
        assert "owner_id" in sql
        assert 42 in params

    async def test_admin_role_no_rls_in_aggregate(self):
        kirak = _make_rls_kirak()
        cursor = kirak.db.acquire.return_value.cursor.return_value
        cursor.fetchone = AsyncMock(return_value={"count": 10})
        builder = GraphQLQueryBuilder(kirak, _ADMIN)
        await builder.execute_aggregate_query(
            "docs", {"aggregates": [{"func": "COUNT", "field": "*", "alias": "count"}]}
        )
        sql, params = cursor.execute.call_args[0]
        assert "WHERE" not in sql


# ---------------------------------------------------------------------------
# Open-model denial: no access block = 403 for all callers
# ---------------------------------------------------------------------------


class TestOpenModelDenial:
    def test_no_access_block_raises_403_for_admin(self):
        t = KirakGraphQLTranslator({"open": {"table_name": "open", "fields": {}}})
        with pytest.raises(PermissionDenied) as exc:
            t.translate_to_operations("{ open { id } }", _ADMIN)
        assert exc.value.status_code == 403

    def test_no_access_block_raises_403_for_guest(self):
        _GUEST = {"id": None, "role": "guest", "token": None}
        t = KirakGraphQLTranslator({"open": {"table_name": "open", "fields": {}}})
        with pytest.raises(PermissionDenied) as exc:
            t.translate_to_operations("{ open { id } }", _GUEST)
        assert exc.value.status_code == 403

    def test_model_with_access_block_is_checked_normally(self):
        result = KirakGraphQLTranslator(_MODELS).translate_to_operations(
            "{ posts { id } }", _ADMIN
        )
        assert result["operations"][0]["model"] == "posts"


# ---------------------------------------------------------------------------
# Introspection: requires authentication
# ---------------------------------------------------------------------------


class TestIntrospectionAuth:
    def _graphql_op(self, token):
        return {"role": "user" if token else "guest", "token": token, "user_id": 1}

    async def test_introspection_always_raises_403(self):
        from kirak.core.operations.graphql import _graphql
        kirak = _make_mock_kirak()
        for token in (None, "valid-token"):
            user = self._graphql_op(token)
            with pytest.raises(PermissionDenied) as exc:
                await _graphql(kirak, "graphql", {"query": "{ __schema { queryType { name } } }"}, user)
            assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# MutationExecutor._do_restore -- forwards input+where to _restore
# ---------------------------------------------------------------------------

_RESTORE_MODELS = {
    "articles": {
        "table_name": "articles",
        "soft_delete": True,
        "access": {
            "restore": [{"role": "admin"}],
            "search": [{"role": "admin"}],
        },
        "fields": {
            "id": {"type": "integer", "primary_key": True},
            "title": {"type": "string"},
            "deleted_at": {"type": "datetime"},
        },
    }
}


class TestMutationExecutorRestore:
    @pytest.mark.asyncio
    async def test_restore_forwards_input_as_data_and_where(self, monkeypatch):
        captured = {}

        async def fake_restore(kirak, model_name, params, current_user, conn=None):
            captured["params"] = params
            return {"status": "success", "data": {"restored_count": 1}}

        monkeypatch.setattr("kirak.core.operations.graphql._restore", fake_restore)

        kirak = _make_mock_kirak()
        kirak.models = _RESTORE_MODELS
        executor = MutationExecutor(kirak, _ADMIN)

        await executor.execute(
            "restore",
            "articles",
            {"input": {"deleted_at": None}, "where": {"id": 5}},
            [],
        )

        assert captured["params"]["data"] == {"deleted_at": None}
        assert captured["params"]["where"] == {"id": 5}

    @pytest.mark.asyncio
    async def test_restore_without_input_sends_empty_data_not_missing_key(self, monkeypatch):
        """_do_restore must always include the data key so _restore can validate it."""
        captured = {}

        async def fake_restore(kirak, model_name, params, current_user, conn=None):
            captured["params"] = params
            return {"status": "success", "data": {"restored_count": 0}}

        monkeypatch.setattr("kirak.core.operations.graphql._restore", fake_restore)

        kirak = _make_mock_kirak()
        kirak.models = _RESTORE_MODELS
        executor = MutationExecutor(kirak, _ADMIN)

        await executor.execute(
            "restore",
            "articles",
            {"where": {"id": 5}},
            [],
        )

        assert "data" in captured["params"]
        assert captured["params"]["data"] == {}
        assert captured["params"]["where"] == {"id": 5}


# ---------------------------------------------------------------------------
# MutationExecutor._fetch_by_id: no "search" rule at all is not
# "no row condition", it is no read access, full stop.
# ---------------------------------------------------------------------------

class TestMutationExecutorFetchByIdReadRule:
    @pytest.mark.asyncio
    async def test_no_search_rule_returns_null_not_the_row(self):
        """A role that may update/create a model but has no search (or fetch) rule for
        it at all got the row back unfiltered: allowed_fields still gated which COLUMNS
        came back, but nothing gated which ROWS did."""
        kirak = _make_mock_kirak()
        cursor = kirak.db.acquire().cursor()
        # What the row actually looks like in the DB -- the old code would return this.
        cursor.fetchone = AsyncMock(return_value={"secret": "bob-blind-secret"})
        kirak.models = {
            "blind": {
                "table": "blind",
                "schema": {"secret": {"type": "string"}},
                "access": {"update": [{"role": "user"}]},  # no search / fetch rule
            }
        }
        executor = MutationExecutor(kirak, _USER)
        result = await executor._fetch_by_id("blind", 5, ["secret"])
        assert result["data"] is None

    @pytest.mark.asyncio
    async def test_search_rule_with_a_condition_still_applies_and_returns(self):
        """The fix must not disturb the already-correct case: a role with its own row
        condition on search keeps getting that row's fields back."""
        kirak = _make_mock_kirak()
        cursor = kirak.db.acquire().cursor()
        cursor.fetchone = AsyncMock(return_value={"secret": "own-value"})
        kirak.models = {
            "owned": {
                "table": "owned",
                "schema": {"secret": {"type": "string"}},
                "access": {
                    "update": [{"role": "user"}],
                    "search": [{"role": "user", "condition": "user_id = {user_id}"}],
                },
            }
        }
        executor = MutationExecutor(kirak, _USER)
        result = await executor._fetch_by_id("owned", 5, ["secret"])
        assert result["data"]["secret"] == "own-value"


# ---------------------------------------------------------------------------
# Request bounds: root fields, selections, fragment cycles, depth, rows
# ---------------------------------------------------------------------------

_BOUND_MODELS = {
    "notes": {
        "table": "notes",
        "access": {
            "fetch": [{"role": "admin"}],
            "create": [{"role": "admin"}],
        },
        "schema": {
            "body": {"type": "string"},
            "owner_id": {
                "type": "integer",
                "foreign_key": True,
                "relationship": {"model": "notes", "foreign_key": "id"},
            },
        },
    },
}


def _fan_out_query(levels: int) -> str:
    """Each fragment spreads the next one twice: 2**levels fields from a tiny document."""
    frags = [f"fragment F{i} on notes {{ ...F{i + 1} ...F{i + 1} }}" for i in range(levels)]
    frags.append(f"fragment F{levels} on notes {{ body }}")
    return "{ notes { ...F0 } } " + " ".join(frags)


class TestRequestBounds:
    def _t(self):
        return KirakGraphQLTranslator(_BOUND_MODELS)

    def test_fifty_root_fields_are_allowed(self):
        query = "{ " + " ".join(f"n{i}: notes {{ id }}" for i in range(50)) + " }"
        assert len(self._t().translate_to_operations(query, _ADMIN)["operations"]) == 50

    def test_more_than_fifty_root_fields_are_refused(self):
        query = "{ " + " ".join(f"n{i}: notes {{ id }}" for i in range(51)) + " }"
        with pytest.raises(ValidationError, match="51 root fields"):
            self._t().translate_to_operations(query, _ADMIN)

    def test_fragment_fan_out_is_refused_before_expanding(self):
        # 2**30 fields if expanded; must fail on the selection budget instead
        with pytest.raises(ValidationError, match="more than 1000 fields"):
            self._t().translate_to_operations(_fan_out_query(30), _ADMIN)

    def test_small_fragment_fan_out_is_allowed(self):
        ops = self._t().translate_to_operations(_fan_out_query(4), _ADMIN)
        assert len(ops["operations"][0]["params"]["select"]) == 16

    def test_budget_resets_for_each_document(self):
        t = self._t()
        for _ in range(3):
            t.translate_to_operations(_fan_out_query(8), _ADMIN)

    def test_fragment_cycle_is_a_validation_error(self):
        query = "{ notes { ...A } } fragment A on notes { ...B } fragment B on notes { body ...A }"
        with pytest.raises(ValidationError, match="Fragment 'A' spreads itself"):
            self._t().translate_to_operations(query, _ADMIN)

    def test_same_fragment_twice_in_one_selection_is_not_a_cycle(self):
        query = "{ notes { ...A ...A } } fragment A on notes { body }"
        ops = self._t().translate_to_operations(query, _ADMIN)
        assert [f["name"] for f in ops["operations"][0]["params"]["select"]] == ["body", "body"]

    def test_one_relationship_level_is_allowed(self):
        ops = self._t().translate_to_operations("{ notes { id owner_id { body } } }", _ADMIN)
        assert ops["operations"][0]["params"]["include"][0]["name"] == "owner_id"

    def test_second_relationship_level_is_refused_not_dropped(self):
        query = "{ notes { id owner_id { body owner_id { body } } } }"
        with pytest.raises(ValidationError, match="one level"):
            self._t().translate_to_operations(query, _ADMIN)

    def test_mutation_result_cannot_select_a_relationship(self):
        query = 'mutation { createNotes(input: {body: "x"}) { id owner_id { body } } }'
        with pytest.raises(ValidationError, match="mutation results"):
            self._t().translate_to_operations(query, _ADMIN)

    def test_document_over_token_limit_is_a_syntax_error(self):
        from graphql import GraphQLSyntaxError
        query = "{ notes { " + "body " * 20_001 + "} }"
        with pytest.raises(GraphQLSyntaxError):
            self._t().translate_to_operations(query, _ADMIN)

    async def test_deep_nesting_is_a_400_not_a_500(self):
        from kirak.core.operations.graphql import _graphql
        kirak = _make_mock_kirak()
        kirak.models = _BOUND_MODELS
        query = "{ notes " + "{ body " * 3000 + "}" * 3000 + " }"
        with pytest.raises(ValidationError):
            await _graphql(kirak, "graphql", {"query": query}, _ADMIN)


class TestJoinQueryRowCap:
    def _sql(self, params, max_limit=None):
        from kirak.core.operations.graphql import SQLJoinBuilder
        config = dict(_BOUND_MODELS["notes"])
        if max_limit is not None:
            config["max_limit"] = max_limit
        builder = SQLJoinBuilder(config, _BOUND_MODELS, "admin")
        include = [{"name": "owner_id", "alias": "owner_id", "selections": [{"name": "body", "alias": "body"}]}]
        return builder.build_query({"select": [{"name": "id", "alias": "id"}], "include": include, **params})[0]

    def test_no_limit_defaults_to_ten(self):
        assert self._sql({}).endswith(" LIMIT 10")

    def test_limit_above_default_max_is_clamped(self):
        assert self._sql({"limit": 1_000_000}).endswith(" LIMIT 1000")

    def test_limit_is_clamped_to_model_max_limit(self):
        assert self._sql({"limit": 500}, max_limit=50).endswith(" LIMIT 50")

    def test_limit_below_max_is_kept(self):
        assert self._sql({"limit": 25}).endswith(" LIMIT 25")


# ---------------------------------------------------------------------------
# Unknown arguments are a 400, never ignored
# ---------------------------------------------------------------------------


_ALL_OPERATIONS = ('fetch', 'search', 'create', 'update', 'upsert', 'delete', 'destroy', 'restore')
_OPEN_MODELS = {**_MODELS, 'posts': {**_MODELS['posts'], 'access': {op: [{'role': 'admin'}] for op in _ALL_OPERATIONS}}}


class TestUnknownArguments:
    def _t(self):
        return KirakGraphQLTranslator(_OPEN_MODELS)

    @pytest.mark.parametrize("query, message", [
        ('{ posts(where: {title: "x"}) { id } }', "Unknown argument 'where' on 'posts'"),
        ('{ posts(titel: "x") { id } }', "Unknown argument 'titel' on 'posts'"),
        ('{ posts_aggregate(stauts: "x") { count } }', "Unknown argument 'stauts' on 'posts_aggregate'"),
        ('{ posts { title(upper: true) } }', "'title' takes no arguments"),
        ('mutation { createPosts(data: {title: "x"}) { id } }', "Unknown argument 'data' on 'createPosts'. It takes input."),
        ('mutation { deletePosts(id: 5) }', "Unknown argument 'id' on 'deletePosts'. It takes ids, where."),
    ])
    def test_is_a_validation_error(self, query, message):
        with pytest.raises(ValidationError) as exc:
            self._t().translate_to_operations(query, _ADMIN)
        assert message in exc.value.message
        assert exc.value.status_code == 400

    @pytest.mark.parametrize("query", [
        '{ posts(title: "x", limit: 2, offset: 1, orderBy: {field: "title", dir: "ASC"}) { id } }',
        '{ posts(id: 3, created_at: {gte: "2026-01-01"}) { id } }',
        '{ posts_aggregate(title: "x", groupBy: "title", limit: 5) { count } }',
        'mutation { updatePosts(where: {id: 1}, input: {title: "y"}) { id } }',
        'mutation { deletePosts(ids: [1, 2]) }',
    ])
    def test_known_arguments_still_work(self, query):
        assert self._t().translate_to_operations(query, _ADMIN)["operations"]
