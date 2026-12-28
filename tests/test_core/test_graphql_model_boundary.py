"""GraphQL reaches the same models as REST, and every model can be mutated."""
import pytest

from kirak.core.exceptions import NotFoundError, ValidationError
from kirak.core.operations.graphql import KirakGraphQLTranslator, mutation_root_name

_OPEN = {op: [{"role": "admin"}] for op in
         ("fetch", "search", "create", "update", "upsert", "delete", "destroy", "restore")}

_MODELS = {
    "posts": {
        "table": "posts",
        "access": _OPEN,
        "schema": {
            "title": {"type": "string"},
            "author_id": {"type": "integer", "foreign_key": True,
                          "relationship": {"model": "authors", "foreign_key": "id"}},
        },
    },
    "authors": {"table": "authors", "internal": True, "access": _OPEN,
                "schema": {"name": {"type": "string"}}},
    "order_items": {"table": "order_items", "access": _OPEN, "schema": {"qty": {"type": "integer"}}},
    "blogPost": {"table": "blog_post_camel", "access": _OPEN, "schema": {"title": {"type": "string"}}},
    "Posts": {"table": "posts_capital", "access": _OPEN, "schema": {"title": {"type": "string"}}},
}

_ADMIN = {"id": 1, "role": "admin", "token": "t"}


def _translate(query, models=_MODELS, public_only=True):
    return KirakGraphQLTranslator(models, public_only=public_only).translate_to_operations(query, _ADMIN)


class TestInternalModels:
    """Over HTTP, REST answers 404 for an internal model; so does POST /graphql."""

    @pytest.mark.parametrize("query", [
        "{ authors { id name } }",
        "{ authors_aggregate { count } }",
        'mutation { createAuthors(input: {name: "x"}) { id } }',
        "mutation { destroyAuthors(ids: [1]) { id } }",
    ])
    def test_root_fields_on_an_internal_model_are_not_found(self, query):
        with pytest.raises(NotFoundError) as exc:
            _translate(query)
        assert exc.value.status_code == 404

    def test_a_join_into_an_internal_model_still_works(self):
        ops = _translate("{ posts { id author_id { id name } } }")["operations"]
        assert ops[0]["model"] == "posts"
        assert ops[0]["params"]["include"][0]["name"] == "author_id"

    def test_python_callers_still_reach_internal_models(self):
        """kirak.graphql() from hooks and modules works like kirak.fetch(): every model."""
        op = _translate("{ authors { id } }", public_only=False)["operations"][0]
        assert op["model"] == "authors"

    def test_the_route_sets_public_only(self):
        from unittest.mock import AsyncMock, MagicMock
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from kirak.core.crud_router import get_router

        kirak = MagicMock()
        kirak.graphql = AsyncMock(return_value={"status": "success"})
        app = FastAPI()
        app.include_router(get_router(kirak))
        body = {"query": "{ posts { id } }", "variables": {}, "public_only": False}
        TestClient(app).post("/graphql", json=body)
        assert kirak.graphql.await_args.args[0]["public_only"] is True


class TestMutationNames:
    """A mutation root reaches every model, whatever the case of its name."""

    @pytest.mark.parametrize("model", ["order_items", "blogPost", "Posts", "posts"])
    def test_every_model_is_reachable(self, model):
        # posts and Posts share the root name createPosts; test each without the other.
        other = {"Posts": "posts", "posts": "Posts"}.get(model)
        models = {k: v for k, v in _MODELS.items() if k != other}
        root = mutation_root_name("create", model)
        op = _translate(f'mutation {{ {root}(input: {{}}) {{ id }} }}', models)["operations"][0]
        assert (op["operation"], op["model"]) == ("create", model)

    def test_root_names(self):
        assert mutation_root_name("create", "order_items") == "createOrderItems"
        assert mutation_root_name("update", "blogPost") == "updateBlogPost"
        assert mutation_root_name("delete", "Posts") == "deletePosts"

    def test_snake_case_model_wins_when_two_names_collide(self):
        """blog_post and blogPost both give createBlogPost; the snake_case one keeps it,
        as before, and /docs says blogPost cannot be mutated."""
        models = {"blog_post": _MODELS["order_items"], "blogPost": _MODELS["blogPost"]}
        op = _translate('mutation { createBlogPost(input: {}) { id } }', models)["operations"][0]
        assert op["model"] == "blog_post"

    def test_unknown_mutation_is_still_a_validation_error(self):
        with pytest.raises(ValidationError):
            _translate('mutation { createNothing(input: {}) { id } }')
