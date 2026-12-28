"""The params dict every CRUD operation takes: {"where", "data", <options>}, and the REST query
string split into it."""
import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.utils.route_parameters import ModelRouteParams, bulk_ids, crud_params, split_query


def test_search_text_is_the_search_option():
    params = ModelRouteParams.process_route_parameters({"search": "kirak", "where": {"status": "draft"}}, "search")
    assert params["search_term"] == "kirak"
    assert params["query"] == {"status": "draft"}


@pytest.mark.parametrize("operation,params", [
    ("fetch", {"status": "open"}),
    ("fetch", {"search_term": "x"}),
    ("count", {"limit": 5}),
    ("delete", {"ids": [1, 2]}),
    ("update", {"status": "open", "data": {"x": 1}}),
])
def test_a_key_the_operation_does_not_take_is_refused(operation, params):
    with pytest.raises(ValidationError, match="Unknown parameter"):
        crud_params(operation, params)


def test_a_misplaced_filter_names_where_in_the_message():
    with pytest.raises(ValidationError, match="Filters go under 'where'"):
        crud_params("fetch", {"status": "open"})


def test_where_must_be_an_object():
    with pytest.raises(ValidationError, match="'where' must be an object"):
        crud_params("delete", {"where": [1]})


def test_hook_keys_pass_through():
    assert crud_params("fetch", {"_trace": 1})["_trace"] == 1


def test_the_query_string_splits_into_options_and_filters():
    params = split_query("fetch", {"status": "open", "limit": "5", "order_by": "name", "select": "id"})
    assert params == {"limit": "5", "order_by": "name", "select": "id", "where": {"status": "open"}}


def test_a_delete_query_string_carries_only_chunk_size_as_an_option():
    assert split_query("delete", {"id__in": "1,2", "chunk_size": "10", "limit": "5"}) == {
        "chunk_size": "10", "where": {"id__in": "1,2", "limit": "5"},
    }


def test_only_an_id_in_list_alone_runs_in_chunks():
    assert bulk_ids({"where": {"id__in": [1, 2]}}) == [1, 2]
    assert bulk_ids({"where": {"id__in": [1, 2], "status": "x"}}) is None
    assert bulk_ids({"where": {"id__in": "1,2"}}) is None


@pytest.mark.parametrize("option,value", [
    ("limit", 0), ("limit", -1), ("limit", "-1"), ("offset", -1), ("offset", "-5"), ("page", -1), ("page", "-2"),
])
def test_a_paging_option_out_of_range_is_refused(option, value):
    """A negative limit reached the SQL as LIMIT -1, which SQLite reads as no limit."""
    with pytest.raises(ValidationError, match=option):
        ModelRouteParams.process_route_parameters({option: value}, "fetch")


def test_paging_options_at_their_edges_are_accepted():
    params = ModelRouteParams.process_route_parameters({"limit": 1, "offset": 0, "page": 0}, "fetch")
    assert (params["limit"], params["offset"], params["page"]) == (1, 0, 0)
