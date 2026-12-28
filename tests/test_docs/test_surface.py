"""build_api_surface(): one description of the running API for /docs and openapi.json."""
from fastapi import APIRouter, WebSocket

from kirak.catalog.specs.core import CRUD_OPERATIONS
from kirak.docs.surface import build_api_surface
from tests.test_docs.conftest import TAGS


def _surface(make_app, **kwargs):
    kirak, app = make_app(**kwargs)
    return build_api_surface(kirak, app)


class TestModels:
    def test_internal_models_are_left_out(self, make_app):
        surface = _surface(make_app)
        assert surface.model_names == ["posts", "tags"]  # secrets is internal; users etc. are too

    def test_operations_follow_soft_delete_and_searchable(self, make_app):
        models = {m.name: m for m in _surface(make_app).models}
        assert models["posts"].operations == list(CRUD_OPERATIONS)
        assert models["tags"].operations == ["fetch", "count", "exists", "create", "update", "upsert", "destroy"]

    def test_fields_include_the_ones_kirak_adds(self, make_app):
        posts = next(m for m in _surface(make_app).models if m.name == "posts")
        assert [f.name for f in posts.fields] == [
            "id", "title", "status", "password", "user_id", "created_at", "updated_at", "deleted_at"]
        by_name = {f.name: f for f in posts.fields}
        assert by_name["id"].implicit and by_name["id"].primary_key
        assert by_name["user_id"].relationship == "users"
        assert by_name["status"].enum == ("draft", "published") and by_name["status"].has_default
        assert by_name["password"].write_only
        assert [f.name for f in posts.fields if f.read_only] == ["id", "created_at", "updated_at", "deleted_at"]

    def test_owner_fields_come_from_simple_create_conditions(self, make_app):
        access = {"fetch": [{"role": "user"}], "create": [
            {"role": "user", "condition": "user_id = {user_id}"},
            {"role": "editor", "condition": "user_id = {user_id}"},
            {"role": "guest", "condition": "status = 1 OR user_id = {user_id}"},  # not injected
            {"role": "admin"}]}
        schema = {**TAGS["schema"], "user_id": {"type": "integer"}, "status": {"type": "integer"}}
        tags = _surface(make_app, models={"tags": dict(TAGS, schema=schema, access=access)}).models[0]
        assert [(o.name, o.variable, o.roles) for o in tags.owner_fields] == [
            ("user_id", "user_id", ("user", "editor"))]

    def test_uuid_id(self, make_app):
        models = {"tags": dict(TAGS, id_type="uuid")}
        tags = _surface(make_app, models=models).models[0]
        assert tags.fields[0].type == "uuid" and tags.fields[0].read_only

    def test_rate_limits_are_the_ones_enforced(self, make_app):
        posts = next(m for m in _surface(make_app).models if m.name == "posts")
        assert posts.rate_limits["create"] == {"max_requests": 10, "window_seconds": 60, "per": "user", "from_model": True}
        assert posts.rate_limits["fetch"]["from_model"] is False  # the kirak.json default

    def test_no_rate_limits_when_switched_off(self, make_app):
        manifest = {"database": {"name": "x"}, "rate_limit": {"enabled": False}}
        posts = next(m for m in _surface(make_app, manifest=manifest).models if m.name == "posts")
        assert set(posts.rate_limits.values()) == {None}

    def test_access_and_mutation_roots(self, make_app):
        posts = next(m for m in _surface(make_app).models if m.name == "posts")
        assert posts.access["update"][0] == {"role": "user", "condition": "user_id = {user_id}"}
        assert posts.field_access == {"password": {"read": [], "write": ["user"]}}
        assert posts.mutation_roots["create"] == "createPosts"
        assert "fetch" not in posts.mutation_roots

    def test_slug_defaults_to_model_name(self, make_app):
        surface = _surface(make_app)
        for m in surface.models:
            assert m.slug == m.name

    def test_slug_overrides_url_segment_and_mutation_roots(self, make_app):
        models = {"blog_posts": dict(
            TAGS,
            slug="articles",
            access={"fetch": [{"role": "guest"}], "create": [{"role": "user"}]},
        )}
        m = _surface(make_app, models=models).models[0]
        assert m.name == "blog_posts"
        assert m.slug == "articles"
        assert m.mutation_roots["create"] == "createArticles"


class TestEndpoints:
    def test_crud_methods_come_from_the_routes(self, make_app):
        listed = _surface(make_app).crud_operations
        ops = {}
        for op, method, path in listed:
            ops.setdefault(op, []).append((method, path))
        assert ops["upsert"] == [("PUT", "/api/{model}/upsert")]
        assert ops["restore"] == [("PATCH", "/api/{model}/restore")]
        assert ops["fetch"] == [("GET", "/api/{model}/fetch"), ("POST", "/api/{model}/fetch")]

    def test_graphql_endpoint(self, make_app):
        assert _surface(make_app).graphql.path == "/api/graphql"

    def test_modules_and_custom_routes_are_told_apart(self, make_app):
        def custom(app):
            @app.get("/hello", summary="Say hello", tags=["misc"])
            async def hello(name: str = "x"):
                return {}

            @app.get("/hidden", include_in_schema=False)
            async def hidden():
                return {}

            @app.post("/agent-doc", openapi_extra={"x-agent-doc": "Use this to ping."})
            async def agent_doc():
                """Docstring for humans."""
                return {}

        surface = _surface(make_app, modules=["storage"], custom=custom,
                           manifest={"database": {"name": "x"}, "modules": ["storage"],
                                     "storage": {"default_provider": "local",
                                                 "providers": {"local": {"type": "local"}}}})
        assert [(e.method, e.path) for e in surface.custom] == [("GET", "/hello"), ("POST", "/agent-doc")]
        hello = surface.custom[0]
        assert (hello.summary, hello.tags, hello.query_params) == ("Say hello", ("misc",), ("name",))
        assert surface.custom[1].description == "Use this to ping."
        assert {"auth", "admin", "storage"} <= set(surface.modules)
        assert all(e.path.startswith("/storage/") for e in surface.modules["storage"])

    def test_a_websocket_route_in_a_router_is_not_an_endpoint(self, make_app):
        # FastAPI wraps the routes of an included router; the wrapper of a WebSocket has no dependant.
        def custom(app):
            router = APIRouter()

            @router.get("/hello")
            async def hello():
                return {}

            @router.websocket("/ws/{room}")
            async def chat(websocket: WebSocket, room: str):
                ...

            app.include_router(router)

        surface = _surface(make_app, custom=custom)
        assert [(e.method, e.path) for e in surface.custom] == [("GET", "/hello")]

    def test_no_crud_when_crud_is_not_mounted(self, make_app):
        kirak, app = make_app()
        kirak._crud_prefix = None
        surface = build_api_surface(kirak, app)
        assert (surface.crud_operations, surface.graphql, surface.models) == ([], None, [])


class TestViews:
    ROLES = ("guest", "user", "admin", "editor")

    def test_role_view_matches_the_access_engine(self, make_app):
        from kirak.core.access import AccessPolicyEngine
        from kirak.docs.surface import for_role
        from tests.test_docs.conftest import POSTS

        kirak, app = make_app()
        surface = build_api_surface(kirak, app)
        configs = {"posts": POSTS, "tags": TAGS}
        for role in self.ROLES:
            view = {m.name: m for m in for_role(surface, role).models}
            for model in surface.models:
                for op in model.operations:
                    allowed = AccessPolicyEngine.check_and_get_rls(configs[model.name], op, {"role": role})[0]
                    shown = model.name in view and op in view[model.name].operations
                    assert shown == allowed, (role, model.name, op)

    def test_role_view_hides_fields_the_role_cannot_touch(self, make_app):
        from kirak.docs.surface import for_role
        surface = _surface(make_app)
        admin_posts = next(m for m in for_role(surface, "admin").models if m.name == "posts")
        assert "password" not in [f.name for f in admin_posts.fields]  # read [], write [user]
        assert "password" not in admin_posts.field_access
        user_posts = next(m for m in for_role(surface, "user").models if m.name == "posts")
        assert "password" in [f.name for f in user_posts.fields]

    def test_models_view(self, make_app):
        import pytest
        from kirak.docs.surface import for_models
        surface = _surface(make_app)
        assert for_models(surface, ["tags"]).model_names == ["tags"]
        with pytest.raises(ValueError, match="Unknown models: secrets"):
            for_models(surface, ["tags", "secrets"])  # internal models are not available
