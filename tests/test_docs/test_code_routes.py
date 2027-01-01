"""code_routes: a project's own routes, read from its Python files without running them."""
import textwrap

from kirak.docs.code_routes import code_routes


def _write(root, name, code):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(code), encoding="utf-8")


def _routes(root):
    return [(r["method"], r["path"]) for r in code_routes(root)["routes"]]


def test_routes_on_the_app(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import FastAPI
        app = FastAPI()

        @app.get("/health")
        async def health(): ...

        @app.api_route("/ping", methods=["GET", "POST"])
        async def ping(): ...

        async def stats(): ...
        app.add_api_route("/stats", stats, methods=["PUT"])
    """)
    assert _routes(tmp_path) == [("GET", "/health"), ("GET", "/ping"), ("POST", "/ping"), ("PUT", "/stats")]


def test_router_prefixes_add_up_where_it_is_included(tmp_path):
    _write(tmp_path, "src/custom/orders.py", """
        from fastapi import APIRouter

        def register(kirak):
            router = APIRouter(prefix="/orders")
            inner = APIRouter(prefix="/admin")

            @inner.delete("/{order_id}")
            async def remove(order_id: str): ...

            @router.get("")
            async def listing(): ...

            router.include_router(inner)
            kirak.app.include_router(router, prefix="/v1")
    """)
    assert sorted(_routes(tmp_path)) == [("DELETE", "/v1/orders/admin/{order_id}"), ("GET", "/v1/orders")]


def test_a_router_included_from_another_file_by_its_name(tmp_path):
    _write(tmp_path, "api.py", """
        from fastapi import APIRouter
        router = APIRouter()

        @router.post("/signup")
        async def signup(): ...
    """)
    _write(tmp_path, "main.py", """
        from kirak import create_kirak_app
        from api import router
        app = create_kirak_app()
        app.include_router(router, prefix="/public")
    """)
    assert _routes(tmp_path) == [("POST", "/public/signup")]


def test_a_router_never_included_is_not_served(tmp_path):
    _write(tmp_path, "api.py", """
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("/orphan")
        async def orphan(): ...
    """)
    answer = code_routes(tmp_path)
    assert answer["routes"] == []
    assert answer["not_found"] == [{"file": "api.py", "line": 5,
                                    "reason": "its router 'router' is never included in the app"}]


def test_constants_in_an_f_string_are_resolved(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import FastAPI
        MODEL = "contests"
        BASE = "/api"
        app = FastAPI()

        @app.post(f"{BASE}/{MODEL}/{{record_id}}/close")
        async def close(record_id: str): ...

        @app.get(BASE + "/status")
        async def status(): ...
    """)
    routes = code_routes(tmp_path)["routes"]
    assert [(r["path"], r["templated"], r["path_params"]) for r in routes] == [
        ("/api/contests/{record_id}/close", False, ["record_id"]),
        ("/api/status", False, []),
    ]


def test_a_route_per_item_of_a_literal_list(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import FastAPI
        app = FastAPI()
        TRANSITIONS = [{"action": "open"}, {"action": "close"}]

        def add_route(t):
            @app.post(f"/contests/{{record_id}}/{t['action']}")
            async def move(record_id: str): ...

        for t in TRANSITIONS:
            add_route(t)
    """)
    assert _routes(tmp_path) == [("POST", "/contests/{record_id}/open"), ("POST", "/contests/{record_id}/close")]


def test_a_part_known_only_at_run_time_becomes_a_parameter(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import FastAPI
        app = FastAPI()

        def add_route(spec):
            @app.get(f"/reports/{spec['name']}")
            async def report(): ...
    """)
    route = code_routes(tmp_path)["routes"][0]
    assert (route["path"], route["templated"], route["path_params"]) == ("/reports/{name}", True, ["name"])


def test_a_path_that_is_not_a_string_is_listed_as_not_found(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import FastAPI
        app = FastAPI()

        @app.get(compute_path())
        async def handler(): ...
    """)
    answer = code_routes(tmp_path)
    assert answer["routes"] == []
    assert answer["not_found"][0]["reason"] == "the route's path is not a string the code spells out"


def test_where_the_handler_reads_its_arguments(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import Body, Depends, FastAPI, File, Request, UploadFile
        app = FastAPI()

        @app.post("/orders/{order_id}")
        async def update(order_id: str, request: Request, verbose: bool = False, payload: dict = Body(...),
                         user=Depends(current)):
            \"\"\"Update an order.\"\"\"

        @app.post("/avatar")
        async def avatar(file: UploadFile = File(...)): ...
    """)
    update, avatar = code_routes(tmp_path)["routes"]
    assert (update["summary"], update["path_params"], update["query_params"], update["body"]) == (
        "Update an order.", ["order_id"], ["verbose"], "json")
    assert avatar["body"] == "form"


def test_a_file_that_does_not_parse_is_skipped(tmp_path):
    _write(tmp_path, "broken.py", "def (:\n")
    assert code_routes(tmp_path) == {"routes": [], "not_found": []}


def test_a_route_left_out_of_openapi_is_marked_hidden(tmp_path):
    _write(tmp_path, "main.py", """
        from fastapi import APIRouter, FastAPI
        app = FastAPI()
        internal = APIRouter(prefix="/internal", include_in_schema=False)

        @app.get("/health", include_in_schema=False)
        async def health(): ...

        @app.get("/ping")
        async def ping(): ...

        @internal.get("/stats")
        async def stats(): ...

        app.include_router(internal)
    """)
    assert {r["path"]: r["hidden"] for r in code_routes(tmp_path)["routes"]} == {
        "/health": True, "/ping": False, "/internal/stats": True}
