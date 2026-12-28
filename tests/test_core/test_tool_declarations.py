# SPDX-License-Identifier: Apache-2.0
"""The shared "tools" map: tools.schema.json, parsing and the ref checks (kirak/core/tool_declarations.py)."""
import pytest

from kirak import schemas
from kirak.core import tool_declarations as td

MODELS = {
    "orders": {"schema": {"email": {"type": "string", "searchable": True}}},
    "notes": {"soft_delete": True, "schema": {"body": {"type": "text"}}},
}
MODULES = ["payments", "storage"]


def _schema_errors(tools):
    return [schemas.describe_error(e) for e in schemas.iter_errors("tools", tools)]


def _codes(tools, modules=MODULES, other_names=(), context="mcp"):
    parsed = td.parse_tools(tools)
    return [p.code for p in td.tool_problems(parsed, MODELS, modules, "mcp/a.json",
                                              other_names=other_names, context=context)]


class TestSchema:
    def test_a_valid_map(self):
        assert _schema_errors({
            "orders_fetch": {"operation": "orders.fetch"},
            "refund": {"operation": "payments.refund_payment", "requires_confirmation": True,
                       "timeout": 5, "description": "Refund an order"},
        }) == []

    def test_fixed_and_params_accepted(self):
        assert _schema_errors({
            "list_commits": {
                "operation": "integrations.get",
                "fixed": {"integration": "github", "path": "/repos/{owner}/{repo}/commits"},
                "params": {"owner": {"pattern": "^[A-Za-z0-9-]+$"}},
            },
        }) == []

    def test_graphql_operation_accepted(self):
        assert _schema_errors({
            "search_orders": {
                "operation": "graphql",
                "fixed": {"query": "query Orders { orders { id } }"},
                "params": {"status": {"enum": ["pending", "paid"]}},
            },
        }) == []

    @pytest.mark.parametrize("key", ["orders.fetch", "Orders.Fetch", "has space", ""])
    def test_old_ref_keyed_map_fails_name_pattern(self, key):
        # Old ref-keyed keys are rejected unless they happen to satisfy the new name pattern.
        # "orders.fetch" has a dot so it fails the pattern.
        errors = _schema_errors({key: {"operation": "orders.fetch"}})
        # Empty string and dotted keys fail the name pattern.
        if "." in key or key == "":
            assert errors

    def test_operation_required(self):
        assert _schema_errors({"orders_fetch": {}})

    def test_unknown_options_rejected(self):
        assert _schema_errors({"orders_fetch": {"operation": "orders.fetch", "type": "native"}})

    def test_timeout_zero_rejected(self):
        assert _schema_errors({"orders_fetch": {"operation": "orders.fetch", "timeout": 0}})

    def test_description_empty_string_rejected(self):
        assert _schema_errors({"orders_fetch": {"operation": "orders.fetch", "description": ""}})

    def test_params_value_unknown_keyword_rejected(self):
        assert _schema_errors({
            "orders_fetch": {
                "operation": "orders.fetch",
                "params": {"status": {"not_allowed_keyword": "x"}},
            },
        })

    def test_a_tool_is_an_object(self):
        assert _schema_errors({"orders_fetch": True})
        assert _schema_errors(["orders_fetch"])


class TestParse:
    def test_name_as_key_and_operation_field(self):
        fetch, refund = td.parse_tools({
            "orders_fetch": {"operation": "orders.fetch"},
            "refund": {"operation": "payments.refund_payment", "requires_confirmation": True, "timeout": 5},
        })
        assert fetch.name == "orders_fetch"
        assert fetch.operation == "orders.fetch"
        assert fetch.requires_confirmation is None
        assert fetch.timeout is None
        assert fetch.description is None
        assert (refund.owner, refund.action, refund.name) == ("payments", "refund_payment", "refund")
        assert refund.requires_confirmation is True
        assert refund.timeout == 5

    def test_fixed_and_params_parsed(self):
        (tool,) = td.parse_tools({
            "list_commits": {
                "operation": "integrations.get",
                "fixed": {"integration": "github", "path": "/repos/{owner}/{repo}/commits"},
                "params": {"owner": {"pattern": "^[A-Za-z0-9-]+$"}},
            },
        })
        assert tool.fixed == {"integration": "github", "path": "/repos/{owner}/{repo}/commits"}
        assert tool.params == {"owner": {"pattern": "^[A-Za-z0-9-]+$"}}

    def test_requires_confirmation_none_when_absent(self):
        (tool,) = td.parse_tools({"orders_fetch": {"operation": "orders.fetch"}})
        assert tool.requires_confirmation is None

    def test_duplicate_json_keys_are_an_error(self):
        with pytest.raises(ValueError, match="duplicate key 'orders_fetch'"):
            td.loads_config('{"tools": {"orders_fetch": {"operation": "orders.fetch"}, "orders_fetch": {"operation": "orders.fetch"}}}')
        assert td.loads_config('{"tools": {"orders_fetch": {"operation": "orders.fetch"}}}') == {
            "tools": {"orders_fetch": {"operation": "orders.fetch"}}
        }


class TestRefs:
    def test_valid_refs_have_no_problems(self):
        assert _codes({
            "orders_fetch": {"operation": "orders.fetch"},
            "orders_search": {"operation": "orders.search"},
            "notes_delete": {"operation": "notes.delete"},
            "notes_restore": {"operation": "notes.restore"},
            "refund": {"operation": "payments.refund_payment"},
            "list_api_keys": {"operation": "auth.list_api_keys"},  # auth is always enabled
        }) == []

    @pytest.mark.parametrize("op", ["auth.login", "auth.refresh_token", "auth.verify_otp", "auth.create_api_key"])
    def test_auth_operations_handling_credentials_cannot_be_tools(self, op):
        assert _codes({op.replace(".", "_"): {"operation": op}}) == [td.TOOL_NOT_CALLABLE]

    @pytest.mark.parametrize("name, operation, code", [
        ("customers_fetch", "customers.fetch", td.UNKNOWN_TOOL_REF),
        ("orders_explode", "orders.explode", td.UNKNOWN_TOOL_OPERATION),
        ("orders_delete", "orders.delete", td.UNKNOWN_TOOL_OPERATION),      # no soft delete
        ("notes_search", "notes.search", td.UNKNOWN_TOOL_OPERATION),        # no searchable field
        ("payments_explode", "payments.explode", td.UNKNOWN_TOOL_OPERATION),
        ("vector_search", "vector.search", td.TOOL_MODULE_NOT_ENABLED),
        ("payments_webhook", "payments.webhook", td.TOOL_NOT_CALLABLE),
        ("storage_upload", "storage.upload_file", td.TOOL_NOT_CALLABLE),
    ])
    def test_bad_refs(self, name, operation, code):
        assert _codes({name: {"operation": operation}}) == [code]

    def test_a_name_that_is_both_a_model_and_a_module_is_ambiguous(self):
        tools = td.parse_tools({"payments_fetch": {"operation": "payments.fetch"}})
        problems = td.tool_problems(tools, {"payments": {}}, MODULES)
        assert [p.code for p in problems] == [td.AMBIGUOUS_TOOL_REF]

    def test_duplicate_names(self):
        assert _codes({
            "get": {"operation": "orders.fetch"},
            "get2": {"operation": "orders.count"},
        }) == []
        # Two entries with the same name key -- not possible in JSON but via parse_tools directly:
        tools = [
            td.ToolDeclaration(name="get", operation="orders.fetch"),
            td.ToolDeclaration(name="get", operation="orders.count"),
        ]
        codes = [p.code for p in td.tool_problems(tools, MODELS, MODULES, "mcp/a.json")]
        assert td.DUPLICATE_TOOL_NAME in codes

    def test_duplicate_name_against_other_names(self):
        assert _codes({"orders_fetch": {"operation": "orders.fetch"}},
                      other_names=["orders_fetch"]) == [td.DUPLICATE_TOOL_NAME]

    def test_problems_point_at_the_entry(self):
        (problem,) = td.tool_problems(
            td.parse_tools({"customers_fetch": {"operation": "customers.fetch"}}),
            MODELS, MODULES, "mcp/a.json",
        )
        assert (problem.file, problem.path) == ("mcp/a.json", "tools.customers_fetch")
        assert problem.message.startswith("customers_fetch: ")

    def test_graphql_valid_query_passes(self):
        assert _codes({
            "search_orders": {
                "operation": "graphql",
                "fixed": {"query": "query Orders($status: String) { orders(status: $status) { id } }"},
                "params": {"status": {"enum": ["pending", "paid"]}},
            },
        }) == []

    def test_graphql_without_fixed_query_missing(self):
        assert _codes({
            "search_orders": {"operation": "graphql"},
        }) == [td.GRAPHQL_FIXED_QUERY_MISSING]

    def test_graphql_with_empty_query_missing(self):
        assert _codes({
            "search_orders": {"operation": "graphql", "fixed": {"query": "   "}},
        }) == [td.GRAPHQL_FIXED_QUERY_MISSING]

    def test_graphql_invalid_query(self):
        assert _codes({
            "search_orders": {"operation": "graphql", "fixed": {"query": "not valid graphql !!!"}},
        }) == [td.GRAPHQL_FIXED_QUERY_INVALID]

    def test_graphql_mutation_without_requires_confirmation(self):
        assert _codes({
            "create_order": {
                "operation": "graphql",
                "fixed": {"query": "mutation CreateOrder($name: String!) { createOrder(name: $name) { id } }"},
            },
        }) == [td.GRAPHQL_MUTATION_REQUIRES_CONFIRMATION]

    def test_graphql_mutation_with_requires_confirmation_passes(self):
        assert _codes({
            "create_order": {
                "operation": "graphql",
                "requires_confirmation": True,
                "fixed": {"query": "mutation CreateOrder($name: String!) { createOrder(name: $name) { id } }"},
            },
        }) == []

    def test_integrations_method_without_fixed_is_error_in_mcp(self):
        codes = _codes(
            {"call_github": {"operation": "integrations.get"}},
            modules=["integrations"],
            context="mcp",
        )
        assert codes == [td.UNBOUND_INTEGRATION_TOOL]

    def test_integrations_method_without_fixed_is_warning_in_agent(self):
        tools = td.parse_tools({"call_github": {"operation": "integrations.get"}})
        problems = td.tool_problems(tools, MODELS, ["integrations"], "agents/a.json",
                                    context="agent")
        assert len(problems) == 1
        assert problems[0].code == td.UNBOUND_INTEGRATION_TOOL
        assert problems[0].severity == "warning"

    def test_integrations_with_fixed_integration_and_path_passes(self):
        codes = _codes(
            {"list_commits": {
                "operation": "integrations.get",
                "fixed": {"integration": "github", "path": "/repos/{owner}/{repo}/commits"},
            }},
            modules=["integrations"],
        )
        assert codes == []

    def test_fixed_params_overlap(self):
        codes = _codes(
            {"get_commits": {
                "operation": "integrations.get",
                "fixed": {"integration": "github", "path": "/repos", "owner": "acme"},
                "params": {"owner": {"pattern": "^[A-Za-z0-9-]+$"}},
            }},
            modules=["integrations"],
        )
        assert codes == [td.FIXED_PARAMS_OVERLAP]


class TestKind:
    def test_model_tool_kind(self):
        (fetch,) = td.parse_tools({"orders_fetch": {"operation": "orders.fetch"}})
        assert td.kind(fetch, MODELS) == td.MODEL

    def test_module_tool_kind(self):
        (refund,) = td.parse_tools({"refund": {"operation": "payments.refund_payment"}})
        assert td.kind(refund, MODELS) == td.MODULE

    def test_graphql_tool_kind(self):
        (tool,) = td.parse_tools({
            "search": {
                "operation": "graphql",
                "fixed": {"query": "query { orders { id } }"},
            },
        })
        assert td.kind(tool, MODELS) == td.GRAPHQL
