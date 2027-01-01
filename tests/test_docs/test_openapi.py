"""openapi.json with one set of CRUD paths per model (kirak/docs/openapi.py)."""
import pytest
from openapi_spec_validator import validate

from kirak.core.error_response import create_error_response, create_success_response
from kirak.core.exceptions import NotFoundError


def _custom(app):
    @app.get("/hello", summary="Say hello", tags=["misc"])
    async def hello(name: str = "x"):
        return {}


@pytest.fixture
def built(make_app):
    kirak, app = make_app(custom=_custom)
    return app.openapi(), kirak


class TestDocument:
    def test_is_valid_openapi_3_1(self, built):
        doc, _ = built
        validate(doc)
        assert doc["openapi"].startswith("3.1")

    def test_cached(self, make_app):
        _, app = make_app()
        assert app.openapi() is app.openapi()


class TestPaths:
    def test_concrete_paths_replace_the_catch_all(self, built):
        paths = built[0]["paths"]
        assert not [p for p in paths if "{model_name}" in p]
        assert "/api/posts/fetch" in paths and "/api/tags/create" in paths
        assert not [p for p in paths if "/secrets/" in p]  # internal

    def test_operations_per_model(self, built):
        paths = built[0]["paths"]
        assert "/api/posts/delete" in paths and "/api/posts/restore" in paths
        assert "/api/tags/delete" not in paths and "/api/tags/restore" not in paths
        assert "/api/tags/search" not in paths  # no searchable field

    def test_methods_come_from_the_routes(self, built):
        paths = built[0]["paths"]
        assert "put" in paths["/api/posts/upsert"]
        assert "patch" in paths["/api/posts/restore"]
        assert "delete" in paths["/api/posts/destroy"]

    def test_other_routes_are_unchanged(self, built):
        paths = built[0]["paths"]
        assert paths["/hello"]["get"]["summary"] == "Say hello"
        assert "post" in paths["/auth/login"]
        assert "/api/graphql" in paths

    def test_slug_overrides_path_segment(self, make_app):
        from tests.test_docs.conftest import TAGS
        models = {"blog_posts": dict(
            TAGS,
            slug="articles",
            access={"fetch": [{"role": "guest"}], "create": [{"role": "user"}]},
        )}
        _, app = make_app(models=models)
        paths = app.openapi()["paths"]
        assert "/api/articles/fetch" in paths
        assert "/api/articles/create" in paths
        assert not any("/blog_posts/" in p for p in paths)


class TestSchemas:
    def test_record_and_request_shapes(self, built):
        schemas = built[0]["components"]["schemas"]
        posts, create = schemas["Posts"], schemas["PostsCreate"]
        assert "password" not in posts["properties"]
        assert posts["properties"]["id"]["readOnly"] is True
        assert create["properties"]["password"]["writeOnly"] is True
        assert "id" not in create["properties"] and "created_at" not in create["properties"]
        assert create["required"] == ["title", "user_id"]  # status has a default
        assert create["properties"]["title"]["maxLength"] == 200
        assert create["properties"]["status"]["enum"] == ["draft", "published"]
        assert create["properties"]["user_id"]["x-kirak-relationship"] == {"model": "users"}
        assert posts["x-kirak-field-access"] == {"password": {"read": [], "write": ["user"]}}

    def test_envelope_components_match_error_response(self, built):
        schemas = built[0]["components"]["schemas"]
        assert set(schemas["KirakSuccess"]["required"]) == set(create_success_response(data=None))
        assert set(schemas["KirakError"]["required"]) == set(create_error_response(NotFoundError("x")))


class TestOperations:
    def test_security_follows_access(self, built):
        paths = built[0]["paths"]
        assert {} in paths["/api/posts/fetch"]["get"]["security"]  # guest may fetch
        assert {} not in paths["/api/posts/create"]["post"]["security"]

    def test_wildcard_role_makes_the_credential_optional(self, make_app):
        models = {"notes": {"table": "notes", "schema": {"body": {"type": "text"}},
                            "access": {"fetch": [{"role": "*"}], "create": [{"role": "user"}]}}}
        _, app = make_app(models=models)
        paths = app.openapi()["paths"]
        assert {} in paths["/api/notes/fetch"]["get"]["security"]
        assert {} not in paths["/api/notes/create"]["post"]["security"]

    def test_access_and_rate_limit_extensions(self, built):
        create = built[0]["paths"]["/api/posts/create"]["post"]
        assert create["x-kirak-access"] == [{"role": "user"}]
        assert create["x-kirak-rate-limit"] == {"max_requests": 10, "window_seconds": 60, "per": "user"}
        assert "X-RateLimit-Remaining" in create["responses"]["200"]["headers"]

    def test_read_parameters(self, built):
        fetch = built[0]["paths"]["/api/posts/fetch"]["get"]
        names = [p.get("name") for p in fetch["parameters"]]
        assert "order_by" in names and "title" in names and "password" not in names
        assert "gte" in fetch["x-kirak-filter-operators"]
        search = built[0]["paths"]["/api/posts/search"]["get"]
        assert search["parameters"][0]["name"] == "search"
        body = built[0]["paths"]["/api/posts/fetch"]["post"]
        assert "where" in body["requestBody"]["content"]["application/json"]["schema"]["properties"]
        delete = built[0]["paths"]["/api/posts/destroy"]["delete"]
        assert "requestBody" not in delete and "title" in [p.get("name") for p in delete["parameters"]]
        assert search["x-kirak-searchable"] == ["title"]

    def test_filter_parameters_have_the_fields_type(self, make_app):
        models = {"items": {"table": "items", "access": {"fetch": [{"role": "guest"}], "destroy": [{"role": "admin"}]},
                            "schema": {"views": {"type": "integer"}, "price": {"type": "decimal"},
                                       "live": {"type": "boolean"}, "day": {"type": "date"},
                                       "kind": {"type": "string", "enum": ["a", "b"], "default": "a"}}}}
        _, app = make_app(models=models)
        doc = app.openapi()
        validate(doc)
        for path, method in (("/api/items/fetch", "get"), ("/api/items/destroy", "delete")):
            types = {p["name"]: p["schema"] for p in doc["paths"][path][method]["parameters"] if "name" in p}
            assert types["views"] == {"type": "integer"} and types["price"] == {"type": "number"}
            assert types["live"] == {"type": "boolean"} and types["day"] == {"type": "string", "format": "date"}
            assert types["kind"] == {"type": "string", "enum": ["a", "b"]}
            assert types["id"] == {"type": "string", "format": "uuid"}

    def test_every_crud_operation_describes_its_answer(self, built):
        for path, methods in built[0]["paths"].items():
            if not path.startswith(("/api/posts/", "/api/tags/")):
                continue
            for operation in methods.values():
                schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
                assert schema["allOf"][1]["properties"]["data"], path

    def test_count_groups_by_a_readable_field(self, built):
        count = built[0]["paths"]["/api/posts/count"]["get"]
        fields = count["parameters"][0]["schema"]["enum"]
        assert "status" in fields and "password" not in fields

    def test_a_bulk_update_takes_records_with_their_id_and_no_where(self, built):
        body = built[0]["paths"]["/api/posts/update"]["put"]["requestBody"]["content"]["application/json"]["schema"]
        single, bulk = body["anyOf"]
        assert single["required"] == ["where", "data"] and bulk["required"] == ["data"]
        records = body["properties"]["data"]["oneOf"][1]
        assert records["type"] == "array" and records["items"]["allOf"][1]["required"] == ["id"]
    def test_graphql_lists_root_fields(self, built):
        graphql = built[0]["paths"]["/api/graphql"]["post"]
        assert graphql["x-kirak-graphql"]["posts"]["query"] == ["posts", "posts_aggregate"]
        assert "createPosts" in graphql["x-kirak-graphql"]["posts"]["mutations"]
        assert "Introspection is disabled" in graphql["description"]


def test_without_crud_fastapi_document_is_left_alone(make_app):
    kirak, app = make_app()
    app.openapi_schema = None
    kirak._crud_prefix = None
    from fastapi import FastAPI
    app.openapi = FastAPI.openapi.__get__(app)
    kirak._install_openapi()
    assert "/api/{model_name}/fetch" in app.openapi()["paths"]


def test_not_public_also_guards_an_app_passed_to_kirak(make_app):
    """Kirak(app=FastAPI()) registers exception handlers so KirakException -> JSON envelope."""
    from fastapi.testclient import TestClient
    kirak, app = make_app(manifest={"database": {"name": "x"}, "openapi": {"public": False}})
    response = TestClient(app, raise_server_exceptions=False).get("/openapi.json")
    assert response.status_code == 401


PAYMENTS_MANIFEST = {
    "database": {"name": "x"},
    "modules": ["payments"],
    "payments": {"default_provider": "main", "providers": {"main": {"type": "stripe"}}},
}


class TestModuleOperations:
    """Module routes that run a catalog operation get its params as their request body."""

    @pytest.fixture
    def paths(self, make_app):
        _, app = make_app(manifest=PAYMENTS_MANIFEST, modules=["payments"])
        doc = app.openapi()
        validate(doc)
        return doc["paths"]

    def _path(self, paths, suffix):
        return next(v for k, v in paths.items() if k.endswith(suffix))

    def test_json_body_comes_from_the_operation_spec(self, paths):
        initiate = self._path(paths, "/payments/initiate")["post"]
        body = initiate["requestBody"]["content"]["application/json"]["schema"]
        assert body["required"] == ["user_id", "amount", "currency", "name", "type"]
        assert body["properties"]["amount"]["type"] == "integer"
        assert body["properties"]["type"]["enum"] == ["one_time", "subscription"]
        assert "stripe" in body["properties"]["subscription_plan_id"]["x-kirak-providers"]
        assert initiate["x-kirak-operation"] == "payments.initiate_payment"
        assert initiate["x-kirak-effect"] == "write"
        assert initiate["description"].startswith("Start a hosted checkout")

    def test_path_and_query_params_are_not_body_fields(self, paths):
        detach = self._path(paths, "/payments/methods/{payment_method_id}")["delete"]
        assert "requestBody" not in detach
        assert detach["x-kirak-effect"] == "destructive"

    def test_route_without_json_body_keeps_its_own(self, paths):
        webhook = self._path(paths, "/payments/webhook/{service}")["post"]
        assert "requestBody" not in webhook
        assert "x-kirak-route-fills" not in webhook


class TestInstanceNames:
    """A param that takes a provider instance name lists the app's configured instances as its enum,
    in the path or the body; a path parameter that fills a param is not also a body field."""

    @pytest.fixture
    def paths(self, make_app, monkeypatch):
        monkeypatch.setenv("KIRAK_PAYMENT_ALT_SECRET_KEY", "sk_test_alt")
        monkeypatch.setenv("KIRAK_AUTH_ENCRYPTION_KEYS", "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")
        monkeypatch.setenv("KIRAK_INTEGRATION_GH_CLIENT_SECRET", "x")
        monkeypatch.setenv("KIRAK_INTEGRATION_ACME_API_KEY", "x")
        manifest = {
            "database": {"name": "x"},
            "modules": ["payments", "integrations"],
            "payments": {"default_provider": "main", "providers": {
                "main": {"type": "stripe"}, "alt": {"type": "stripe"}}},
            "integrations": {"providers": {
                "gh": {"profile": "github", "client_id": "x"},
                "acme": {"type": "api_key", "base_url": "https://api.acme.example", "key_owner": "app",
                         "auth_header": "Authorization"}}},
        }
        _, app = make_app(manifest=manifest, modules=["payments", "integrations"])
        doc = app.openapi()
        validate(doc)
        return doc["paths"]

    def _path_param(self, operation, name):
        return next(p for p in operation["parameters"] if p["name"] == name)["schema"]

    def _body(self, operation):
        return operation["requestBody"]["content"]["application/json"]["schema"]

    def test_a_body_field_lists_the_instances(self, paths):
        initiate = paths["/payments/initiate"]["post"]
        assert self._body(initiate)["properties"]["provider"]["enum"] == ["main", "alt"]

    def test_a_path_parameter_lists_the_instances(self, paths):
        webhook = paths["/payments/webhook/{service}"]["post"]
        assert self._path_param(webhook, "service")["enum"] == ["main", "alt"]
        connect = paths["/integrations/{name}/connect"]["post"]
        assert self._path_param(connect, "name")["enum"] == ["gh", "acme"]
        assert self._path_param(paths["/integrations/{name}/proxy"]["get"], "name")["enum"] == ["gh", "acme"]

    def test_a_param_filled_from_a_renamed_path_parameter_is_not_a_body_field(self, paths):
        for path, method in (("/integrations/{name}/connect", "post"), ("/integrations/{name}/key", "put"),
                             ("/integrations/{name}/connections/{connection_id}/site", "put")):
            operation = paths[path][method]
            body = self._body(operation)
            assert "integration" not in body["properties"]
            assert "integration" not in body.get("required", [])
            assert "x-kirak-route-path-fills" not in operation

    def test_no_enum_without_configured_instances(self):
        from kirak.catalog.assemble import find_operation
        from kirak.docs.openapi import _list_instances
        from kirak.docs.surface import Endpoint

        described = {"parameters": [{"name": "service", "in": "path", "schema": {"type": "string"}}]}
        endpoint = Endpoint(method="POST", path="/payments/webhook/{service}", path_params=("service",))
        _list_instances(described, endpoint, find_operation("payments.webhook"), {"storage": ("files",)}, {})
        assert "enum" not in described["parameters"][0]["schema"]

    def test_a_query_parameter_and_a_form_field_list_the_instances(self):
        from kirak.catalog.assemble import find_operation
        from kirak.docs.openapi import _list_instances
        from kirak.docs.surface import Endpoint

        query = {"parameters": [{"name": "provider", "in": "query", "schema": {"type": "string"}}]}
        _list_instances(query, Endpoint(method="GET", path="/storage/url"), find_operation("storage.get_url"),
                        {"storage": ("files", "media")}, {})
        assert query["parameters"][0]["schema"]["enum"] == ["files", "media"]

        schemas = {"Body_upload": {"type": "object", "properties": {"provider": {"type": "string"}}}}
        form = {"requestBody": {"content": {"multipart/form-data": {
            "schema": {"$ref": "#/components/schemas/Body_upload"}}}}}
        _list_instances(form, Endpoint(method="POST", path="/storage/upload/file"),
                        find_operation("storage.upload_file"), {"storage": ("files",)}, schemas)
        assert schemas["Body_upload"]["properties"]["provider"]["enum"] == ["files"]


class TestModuleAnswers:
    """An operation's declared result is its route's 200 answer, inside the success envelope."""

    @pytest.fixture
    def paths(self, built):
        return built[0]["paths"]

    def _answer(self, paths, path, method="post", code="200"):
        return paths[path][method]["responses"][code]["content"]["application/json"]["schema"]

    def test_the_result_is_the_envelopes_data(self, paths):
        login = self._answer(paths, "/auth/login")
        assert login["required"] == ["statusCode", "status", "message", "data"]
        data = login["properties"]["data"]
        assert data["required"] == ["user", "accessToken", "expiresIn"]
        assert data["properties"]["expiresIn"]["examples"] == [3600]

    def test_a_list_answer(self, paths):
        data = self._answer(paths, "/auth/api-keys/list", "get")["properties"]["data"]
        assert data["type"] == "array"
        assert "api_key" not in data["items"]["properties"]

    def test_an_html_page_keeps_its_own_answer(self, paths):
        page = paths["/auth/verify-email"]["get"]["responses"]["200"]
        assert "application/json" not in page.get("content", {})

    def test_a_redirect_claims_no_json_answer(self, make_app):
        manifest = {"database": {"name": "x"}, "auth": {"social": {"google": {"client_id": "id"}}}}
        _, app = make_app(manifest=manifest)
        login = next(v for k, v in app.openapi()["paths"].items() if k.endswith("/{provider}/login"))
        assert "200" not in login["get"]["responses"]


class TestRouteAnswers:
    """A route that runs no operation declares its 200 answer itself (route_answer)."""

    def test_an_enveloped_answer(self, built):
        listing = built[0]["paths"]["/admin/rate-limits"]["get"]["responses"]["200"]["content"]["application/json"]
        assert listing["schema"]["required"] == ["statusCode", "status", "message", "data"]
        assert listing["schema"]["properties"]["data"]["items"]["required"] == ["key", "count"]

    def test_a_plain_json_answer(self, make_app):
        _, app = make_app(modules=["monitoring"])
        ping = next(v for k, v in app.openapi()["paths"].items() if k.endswith("/ping"))
        schema = ping["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema["properties"]["status"] == {"type": "string", "enum": ["ok"]}
        assert "statusCode" not in schema["properties"]


def test_a_tenant_models_create_body_does_not_require_the_tenant_column(make_app):
    """A create may leave the tenant column out (taken from a parent or the default tenant)."""
    from tests.test_docs.test_markdown import TestTenantModels
    kirak, app = make_app(models={"companies": TestTenantModels.COMPANIES, "projects": TestTenantModels.PROJECTS})
    document = app.openapi()
    validate(document)
    create = document["components"]["schemas"]["ProjectsCreate"]
    assert create["required"] == ["name"]
    assert "company_id" in create["properties"]
