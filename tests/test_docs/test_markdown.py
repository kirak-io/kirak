"""GET /docs content: render_markdown() over the surface of a real mounted app."""
import re

import pytest

from kirak.core.error_response import create_error_response, create_success_response
from kirak.core.exceptions import NotFoundError
from kirak.core.operations.graphql import KirakGraphQLTranslator
from kirak.core.utils.query_builder import FILTER_OPERATORS
from kirak.docs.markdown import graphql_examples, render_markdown
from kirak.docs.surface import build_api_surface
from tests.test_docs.conftest import POSTS, TAGS

STORAGE_MANIFEST = {
    "database": {"name": "x"},
    "modules": ["payments", "storage"],
    "payments": {"default_provider": "main", "providers": {"main": {"type": "stripe"}}},
    "storage": {"default_provider": "local", "providers": {"local": {"type": "local"}},
                "image_max_size": "3mb"},
}


def _render(make_app, **kwargs):
    kirak, app = make_app(**kwargs)
    surface = build_api_surface(kirak, app)
    return render_markdown(surface, kirak), surface, kirak


@pytest.fixture
def doc(make_app):
    return _render(make_app, manifest=STORAGE_MANIFEST, modules=["payments", "storage"],
                   custom=_custom_routes)[0]


def _custom_routes(app):
    @app.get("/hello", summary="Say hello", tags=["misc"])
    async def hello(name: str = "x"):
        return {}

    @app.post("/ping-agent", tags=["misc"], openapi_extra={"x-agent-doc": "Ping for agents.\nSend nothing."})
    async def ping_agent():
        """Docstring for humans."""
        return {}


def _section(doc, title):
    match = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", doc, re.S | re.M)
    assert match, title
    return match.group(1)


class TestStructure:
    def test_sections_in_order(self, doc):
        headings = re.findall(r"^## (.+)$", doc, re.M)
        assert headings == ["Quick Reference", "Not Supported", "Authentication", "Responses",
                            "CRUD Operations", "Models", "GraphQL", "Modules", "Custom Endpoints",
                            "System APIs"]

    def test_quick_reference(self, doc):
        quick = _section(doc, "Quick Reference")
        assert "- GraphQL: `POST /api/graphql`" in quick
        assert "- Modules: " in quick and "payments" in quick
        assert "- Custom endpoints: 2" in quick
        assert "- Exact request and response schemas: `GET /openapi.json`" in quick

    def test_no_openapi_link_when_it_is_off(self, make_app):
        kirak, app = make_app()
        app.openapi_url = None  # what openapi.enabled: false does in create_kirak_app()
        assert "openapi.json" not in render_markdown(build_api_surface(kirak, app), kirak)

    def test_ascii_and_title(self, doc):
        assert doc.isascii()
        assert doc.startswith("# Docs Test API Reference\n")  # "API" is not doubled

    def test_internal_models_are_never_mentioned(self, doc):
        assert "secrets" not in doc
        assert "- Models: posts, tags; CRUD at `/api/{model}/<operation>`\n" in doc

    def test_no_secret_values(self, doc):
        assert "sk_test_docs" not in doc and "k" * 40 not in doc


class TestSluggedModel:
    """A model with a slug is reached at its slug; /docs gave the model key."""

    def test_the_paths_given_are_the_mounted_routes(self, make_app):
        doc, _, kirak = _render(make_app, models={"posts": POSTS, "lt_slugged": {**TAGS, "slug": "things"}})
        paths = kirak.app.openapi()["paths"]
        assert "/api/things/fetch" in paths and "/api/lt_slugged/fetch" not in paths
        quick = _section(doc, "Quick Reference")
        assert "- Models: things (model `lt_slugged`), posts; CRUD at `/api/{model}/<operation>`\n" in quick
        model = _section(doc, "Models")
        assert "### lt_slugged\n\nURL name: `things` (REST `/api/things/<operation>`, GraphQL `things`)\n" in model


class TestCrud:
    def test_one_table_with_methods_from_the_routes(self, doc):
        crud = _section(doc, "CRUD Operations")
        assert "| upsert | PUT | `/api/{model}/upsert` |" in crud
        assert "| restore | PATCH | `/api/{model}/restore` |" in crud
        # One set of endpoints, not one per model: fetch has its GET route and its POST one.
        assert crud.count("| fetch | GET |") == 1 and crud.count("| fetch | POST |") == 1

    def test_returns_column(self, doc):
        crud = _section(doc, "CRUD Operations")
        assert "| Returns (`data`) |" in crud
        assert "| `{updated_count, id}`, `id` a list" in crud and "updated_ids" in crud and "| `{restored_count}` |" in crud
        assert "REST does not expand relationships" in crud

    def test_filter_operators_match_the_parser(self, doc):
        for op in FILTER_OPERATORS:
            assert f"`{op.lstrip('_')}`" in _section(doc, "CRUD Operations")

    def test_error_codes_of_core_and_mounted_modules(self, doc):
        responses = _section(doc, "Responses")
        assert "- `VALIDATION_ERROR` (400): " in responses
        assert "- `HTTP_ERROR`: " in responses  # no fixed status
        assert "From auth:\n- `MISSING_TOKEN` (401): " in responses
        assert "- `TOKEN_EXPIRED` (401): " in responses
        assert "From storage:\n- `STORAGE_ERROR`: " in responses  # the status follows details.kind
        assert "`TOKEN_EXPIRED`" in _section(doc, "Authentication")  # the refresh instruction

    def test_envelope_matches_error_response(self, doc):
        documented = [set(re.findall(r'"(\w+)":', line)) for line in _section(doc, "Responses").splitlines()
                      if line.startswith('{"statusCode"')]
        assert documented[0] == set(create_success_response(data=None))
        assert documented[1] == set(create_error_response(NotFoundError("x")))


class TestModels:
    def test_compact_blocks(self, doc):
        models = _section(doc, "Models")
        assert "- title: string [required, searchable, max 200]" in models
        assert "- id: uuid [primary key, read-only]" in models
        assert "- created_at: datetime [read-only]" in models
        assert "table:" not in models
        assert '- status: string [one of: draft, published, default "draft"]' in models
        assert "- user_id: uuid [required, -> users]" in models
        assert "- password: string [write-only]" in models
        assert "- update: user (own records: user_id = their user_id), admin" in models
        assert "- field password: read nobody; write user" in models
        assert "Rate limits: create 10 per 60 s per user" in models

    def test_owner_field_filled_on_create(self, make_app):
        posts = dict(POSTS, access=dict(POSTS["access"], create=[
            {"role": "user", "condition": "user_id = {user_id}"}, {"role": "admin"}]))
        doc = _render(make_app, models={"posts": posts})[0]
        assert ("- create and upsert set `user_id` to the caller's `user_id` (user): leave it out; "
                "a different value is denied (403).") in _section(doc, "Models")

    def test_conditions_are_explained_once(self, doc):
        auth = _section(doc, "Authentication")
        assert "means the records whose `user_id` is the caller's" in auth
        assert "`{name}` is the caller's own value" in auth

    def test_other_conditions_are_shown_as_written(self, make_app):
        posts = dict(POSTS, access=dict(POSTS["access"], fetch=[
            {"role": "guest", "condition": "status = 1 OR user_id = {user_id}"}]))
        doc = _render(make_app, models={"posts": posts})[0]
        assert "guest (status = 1 OR user_id = {user_id})" in _section(doc, "Models")

    def test_hard_delete_model_has_no_delete_or_restore(self, doc):
        tags = _section(doc, "Models").split("### tags")[1]
        assert "soft delete: no" in tags

    def test_a_model_whose_mutation_root_is_taken_says_so(self, make_app):
        models = {"blog_post": dict(TAGS, table="bp1"), "blogPost": dict(TAGS, table="bp2")}
        doc = _render(make_app, models=models)[0]
        blog_post_camel = _section(doc, "Models").split("### blogPost")[1]
        assert "GraphQL: no create, update, upsert, destroy mutation" in blog_post_camel


class TestGraphQL:
    def test_section(self, doc):
        graphql = _section(doc, "GraphQL")
        assert "`POST /api/graphql`" in graphql
        assert "Introspection is disabled" in graphql
        assert "one transaction" in graphql

    def test_examples_are_valid_for_the_parser(self, make_app):
        _, surface, kirak = _render(make_app, models={"posts": POSTS})
        examples = graphql_examples(surface)
        translator = KirakGraphQLTranslator(kirak.models, public_only=True)
        query = translator.translate_to_operations(examples["query"], {"role": "guest"})
        assert query["operations"][0]["model"] == "posts"
        mutation = translator.translate_to_operations(examples["mutation"], {"role": "user", "id": 1})
        assert [op["operation"] for op in mutation["operations"]] == ["create", "create"]
        assert mutation["is_mutation"]


class TestModulesAndCustom:
    def test_module_blocks(self, doc):
        modules = _section(doc, "Modules")
        assert "### payments" in modules and "### storage" in modules
        assert "- Providers: main (stripe, default)" in modules
        assert "- `image_max_size`: 3mb" in modules
        assert "`POST /payments/initiate`" in modules
        assert "- Needs a signed-in caller: `Authorization: Bearer` with an access token or an API key, or the auth cookie." in modules
        assert "(form body)" in modules

    def test_system_apis_are_apart_from_the_app_modules(self, doc):
        system = _section(doc, "System APIs")
        assert "- admin: Rate-limit inspection and reset." in system
        assert "do not call them from an app" in system
        assert "/admin/rate-limits" not in doc  # named, never listed
        assert "Their routes are in `/openapi.json`." in system
        assert "### admin" not in _section(doc, "Modules")
        quick = _section(doc, "Quick Reference")
        assert "- Modules: auth, payments, storage\n" in quick
        assert "- System APIs (operators and tooling, not app clients): admin\n" in quick

    def test_operator_modules_are_flagged(self):
        from kirak.catalog.specs import MODULES_BY_NAME
        flagged = {name for name, spec in MODULES_BY_NAME.items() if spec.system_api}
        assert flagged == {"monitoring", "scheduler"}

    def test_auth_notes_are_under_authentication_only(self, doc):
        note = "rejected with 401"
        assert note in _section(doc, "Authentication")
        assert note not in _section(doc, "Modules")

    def test_old_mcp_server_is_not_described(self, make_app):
        def custom(app):
            @app.get("/mcp-tools")
            async def tools():
                return {}

        kirak, app = make_app(custom=custom)
        route = next(r for r in app.routes if getattr(r, "path", "") == "/mcp-tools")
        kirak._route_owners[id(route)] = "mcp"
        assert "/mcp-tools" not in render_markdown(build_api_surface(kirak, app), kirak)

    def test_custom_endpoints(self, doc):
        custom = _section(doc, "Custom Endpoints")
        assert "- `GET /hello` -- Say hello (query: name)" in custom
        assert "- `POST /ping-agent` -- Ping for agents." in custom and "Send nothing." in custom
        assert "Docstring for humans" not in custom


def test_auth_only_app_has_no_crud_sections(make_app):
    kirak, app = make_app()
    kirak._crud_prefix = None
    doc = render_markdown(build_api_surface(kirak, app), kirak)
    assert "## CRUD Operations" not in doc and "## GraphQL" not in doc and "## Models" not in doc


class TestSessionFlow:
    # What each step says it sends and gets back -> the operation that must read or return it.
    OPERATIONS = {
        "register": (["email", "password", "first_name", "last_name"], ["user", "verification_email_sent"]),
        "login": (["email", "password", "mfa_code"], ["user", "accessToken", "refreshToken", "expiresIn"]),
        "refresh_token": (["refreshToken"], ["accessToken", "refreshToken"]),
        "logout": (["token", "logout_type"], []),
    }

    def test_steps_use_the_mounted_paths(self, doc):
        auth = _section(doc, "Authentication")
        assert "1. `POST /auth/register` " in auth
        assert "2. `POST /auth/login` " in auth
        assert "4. `POST /auth/refresh-token` `{\"refreshToken\"}`" in auth
        assert "/auth/{provider}/login" not in auth  # social sign-in is not the login step

    @pytest.mark.parametrize("operation", sorted(OPERATIONS))
    def test_documented_keys_are_the_ones_the_operation_uses(self, operation):
        from pathlib import Path
        import kirak.auth
        source = (Path(kirak.auth.__file__).parent / "operations" / f"{operation}.py").read_text(encoding="utf-8")
        sent, returned = self.OPERATIONS[operation]
        for key in sent:
            assert re.search(rf"""(?:payload\.get\(|(?:text|string)_param\(payload,)\s*['"]{key}['"]""", source), key
        for key in returned:
            assert re.search(rf"""['"]{key}['"]\s*:""", source), key
        if operation == "logout":
            assert "['single', 'all', 'others']" in source


    def test_logout_does_not_claim_to_revoke_the_access_token(self):
        """Logout deletes refresh tokens only; the access token works until it expires."""
        from kirak.docs.markdown import _SESSION_FLOW

        text = next(step[2] for step in _SESSION_FLOW if step[1] == "logout")
        assert "revoked" not in text
        assert "until it expires" in text
        assert "refresh" in text


class TestRestExamples:
    @pytest.mark.parametrize("role", [None, "user", "admin"])
    def test_examples_are_valid_requests(self, make_app, role):
        from urllib.parse import parse_qsl
        from kirak.core.access import AccessPolicyEngine
        from kirak.core.utils.model_manager import ModelManager
        from kirak.core.utils.route_parameters import ModelRouteParams
        from kirak.core.utils.validators import ModelValidator
        from kirak.docs.markdown import rest_examples
        from kirak.docs.surface import for_role

        posts = dict(POSTS, access=dict(POSTS["access"], create=[
            {"role": "user", "condition": "user_id = {user_id}"}, {"role": "admin"}]))
        kirak, app = make_app(models={"posts": posts, "tags": TAGS})
        surface = build_api_surface(kirak, app)
        name, as_role, examples = rest_examples(for_role(surface, role) if role else surface)
        config = {"posts": posts, "tags": TAGS}[name]
        assert as_role == (role or "user")
        routes = {op: path.replace("{model}", name) for op, _, path in surface.crud_operations}
        for op, (_, path, payload) in examples.items():
            assert path == routes[op]
            assert AccessPolicyEngine.check_and_get_rls(config, op, {"role": as_role})[0], op
        created = examples["create"][2]["data"]
        writable = ModelManager.get_allowed_fields_for_role(config, as_role, "write")
        for field_name, value in created.items():
            assert field_name in writable
            ModelValidator.validate_field_value(config, field_name, value, action="create")
        filled = {"user_id"} if as_role == "user" else set()
        required = {n for n, spec in config["schema"].items() if spec.get("required")}
        assert required - filled <= set(created)
        assert ("user_id" in created) == (as_role == "admin")
        if "fetch" in examples:
            query = ModelRouteParams.process_route_parameters(dict(parse_qsl(examples["fetch"][2])))
            assert query["page"] == 1 and set(query["query"]) <= set(config["schema"])

    def test_shown_in_the_crud_section(self, doc):
        crud = _section(doc, "CRUD Operations")
        assert "Examples, on `posts` as role `user`:" in crud
        assert 'POST /api/posts/create {"data": {"title": "text", "user_id": "00000000-0000-4000-8000-000000000000"}}' in crud


class TestViews:
    def test_role_view_says_so(self, make_app):
        from kirak.docs.surface import for_role
        kirak, app = make_app()
        doc = render_markdown(for_role(build_api_surface(kirak, app), "admin"), kirak)
        quick = _section(doc, "Quick Reference")
        assert "- This view: role `admin` only" in quick and "Narrower document" not in quick
        assert "- Models: posts, tags;" in quick  # admin may create in both
        assert "### tags" in doc and "- fetch: user" not in doc

    def test_the_full_document_offers_the_views(self, doc):
        assert "`?role=<role>`" in _section(doc, "Quick Reference")


class TestFocusedPass:
    def test_auth_endpoints_are_grouped_with_their_body_fields(self, doc):
        auth = _section(doc, "Modules").split("### auth")[1].split("### ")[0]
        for group in ("Session:", "Password:", "Email verification:", "One-time codes:", "MFA:",
                      "Social sign-in:", "API keys:"):
            assert f"\n{group}\n" in auth, group
        assert ("`POST /auth/reset-password` -- Set a new password from a reset link\n"
                "  Body: `token`* (string), `new_password`* (string), `confirm_password`* (string)\n") in auth
        assert "FlutterFlow" not in doc and "JWT required" not in doc

    def test_module_body_fields_follow_the_configured_providers(self, doc):
        modules = _section(doc, "Modules")
        payments = modules.split("### payments")[1].split("### ")[0]
        initiate = payments.split("`POST /payments/initiate`")[1].split("\n- ")[0]
        assert ("  Body: `user_id`* (string), `amount`* (integer), `currency`* (string), `name`* (string), "
                "`type`* (string: one_time | subscription)") in initiate
        assert "`save_payment_method`" in initiate  # read by stripe, which is configured
        assert "`price_id`" not in initiate        # paddle only
        onboard = payments.split("`POST /payments/connect/onboard`")[1].split("\n- ")[0]
        assert "  Body: `" not in onboard          # stripe_connect only, none configured
        detach = payments.split("`DELETE /payments/methods/{payment_method_id}`")[1].split("\n- ")[0]
        assert "  Body: `" not in detach           # its only param is in the path
        assert "`*` marks a required one" in modules

    def test_a_single_tag_module_keeps_one_list(self, doc):
        storage = _section(doc, "Modules").split("### storage")[1]
        assert "\nEndpoints:\n" in storage

    def test_fetch_response_is_shown_whole(self, doc):
        crud = _section(doc, "CRUD Operations")
        assert '"data": [{"id": 1, ...}], "pagination": {"limit": 10, "page": 1' in crud
        assert "`pagination` is next to `data`, not inside it" in crud

    def test_not_supported(self, doc):
        missing = _section(doc, "Not Supported")
        assert "REST does not expand relationships" in missing
        assert "no introspection" in missing and "no subscriptions" in missing
        assert "never falls back to guest" in missing

    def test_graphql_join_keeps_the_field_name(self, doc):
        assert "It keeps its foreign-key name" in _section(doc, "GraphQL")


class TestResources:
    def test_unpublished_links_are_not_shown(self, doc):
        from kirak.catalog.specs import resources
        if not any(r.url for r in resources.SDKS + resources.AGENT_INTEGRATIONS):
            assert "Official SDKs" not in doc and "Claude Code" not in doc

    def test_published_links_are_in_the_quick_reference(self, make_app, monkeypatch):
        from kirak.catalog.specs import resources
        from kirak.catalog.types import ResourceSpec
        monkeypatch.setattr(resources, "SDKS",
                            (ResourceSpec("React", "https://x.test/react"), ResourceSpec("Flutter")))
        monkeypatch.setattr(resources, "AGENT_INTEGRATIONS", (ResourceSpec("Claude Code", "https://x.test/cc"),))
        quick = _section(_render(make_app)[0], "Quick Reference")
        assert ("- Official SDKs; use the one for your platform instead of writing HTTP calls: "
                "React <https://x.test/react>\n") in quick
        assert "Flutter" not in quick
        assert "- Kirak integrations for coding agents: Claude Code <https://x.test/cc>" in quick


class TestTenantModels:
    """GET /docs says how a tenant model limits and fills rows."""

    COMPANIES = {"table": "companies", "tenant": {"self": True, "creator_role": "owner"},
                 "schema": {"name": {"type": "string", "required": True}},
                 "access": {"fetch": [{"role": "*"}], "create": [{"role": "user"}],
                            "update": [{"role": "*", "tenant_roles": ["owner"]}]}}
    PROJECTS = {"table": "projects", "tenant": "company_id",
                "schema": {"company_id": {"type": "uuid", "required": True,
                                          "relationship": {"model": "companies", "foreign_key": "id"}},
                           "name": {"type": "string", "required": True}},
                "indexes": [{"columns": ["company_id"]}],
                "access": {"fetch": [{"role": "*"}], "create": [{"role": "*"}],
                           "destroy": [{"role": "*", "tenant_roles": ["owner", "admin"]}]}}

    @pytest.fixture
    def rendered(self, make_app):
        return _render(make_app, models={"companies": self.COMPANIES, "projects": self.PROJECTS})

    def test_a_tenant_model_says_rows_are_limited_and_the_column_is_filled(self, rendered):
        projects = _section(rendered[0], "Models").split("### projects")[1]
        assert "reaches only rows of the caller's tenants (`company_id` among their memberships)" in projects
        assert "`company_id` may be left out: it is taken from a related row, else the caller's default tenant" in projects
        assert "`company_id` cannot change after create (400)." in projects
        assert "* [tenants where they are owner or admin]" in projects

    def test_the_tenant_table_names_the_creator_role(self, rendered):
        companies = _section(rendered[0], "Models").split("### companies")[1].split("### projects")[0]
        assert "reaches only the caller's tenants (`id` among their memberships)" in companies
        assert "create makes the caller a member of the new tenant with role `owner`." in companies

    def test_the_sample_create_leaves_the_tenant_column_out(self, rendered):
        from kirak.docs.markdown import _create_values
        projects = next(m for m in rendered[1].models if m.name == "projects")
        assert _create_values(projects, None) == {"name": "text"}
        assert _create_values(projects, "user") == {"name": "text"}
        assert "company_id" in _create_values(projects, "system")

    def test_a_model_without_tenant_has_no_tenant_lines(self, doc):
        assert "the caller's tenants" not in doc
