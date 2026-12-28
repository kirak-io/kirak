# SPDX-License-Identifier: Apache-2.0
"""Tests for `kirak validate --code` (kirak/validation/code.py): the project's Python files are
read with ast and never imported or run."""
import json
import textwrap

import pytest

from kirak.cli import output
from kirak.validation import validate_code
from tests.test_cli.leak_harness import run_cli

POSTS = {"table": "posts", "schema": {"title": {"type": "string"}}, "access": {"fetch": [{"role": "*"}]}}


def _project(tmp_path, files, modules=None, manifest=None):
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    base = {"database": {"name": "app"}, "modules": modules or []}
    base.update(manifest or {})
    (root / "kirak.json").write_text(json.dumps(base), encoding="utf-8")
    (root / "models" / "posts.json").write_text(json.dumps(POSTS), encoding="utf-8")
    for relative, source in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
    return root


def _hooks(body):
    """A main.py that registers hooks inside on_kirak_ready."""
    return {"main.py": "def on_kirak_ready(kirak):\n" + textwrap.indent(textwrap.dedent(body), "    ")}


def _codes(problems):
    return [p.code for p in problems]


class TestHooks:
    def test_valid_registrations(self, tmp_path):
        root = _project(tmp_path, _hooks('''
            @kirak.on("posts").hook("after_create")
            async def a(result):
                return result

            @kirak.on("users").hook("before_fetch")
            async def b(payload):
                return payload

            @kirak.on("graphql").hook("after_graphql")
            async def c(result):
                return result

            @kirak.auth.hook("after_login")
            async def d(result):
                return result

            @kirak.auth.on().hook("purge_account")
            async def e(payload):
                return payload

            kirak.scheduler.on("scheduler_jobs").hook("before_enqueue")(a)
        '''), modules=["scheduler"])
        problems, not_checked = validate_code(root)
        assert problems == []
        assert not_checked == []

    @pytest.mark.parametrize("registration,code", [
        ('kirak.on("posts").hook("after_creat")(f)', "hook_unknown_event"),
        ('kirak.on("post").hook("after_create")(f)', "hook_unknown_model"),
        ('kirak.on().hook("after_create")(f)', "hook_unknown_model"),
        ('kirak.on("graphql").hook("after_create")(f)', "hook_unknown_event"),
        ('kirak.auth.hook("after_logn")(f)', "hook_unknown_event"),
        ('kirak.auth.hook("after_create")(f)', "hook_unknown_event"),
        ('kirak.on("scheduler_jobs").hook("before_enqueue")(f)', "hook_never_fires"),
        ('kirak.on("posts").hook("after_login")(f)', "hook_never_fires"),
        ('kirak.auth.on("users").hook("after_login")(f)', "hook_never_fires"),
        ('kirak.monitoring.hook("after_fetch")(f)', "hook_module_has_no_hooks"),
        ('kirak.payments.hook("after_webhook")(f)', "hook_module_not_enabled"),
        ('kirak.on("posts").hook()(f)', "hook_decorator_incomplete"),
    ])
    def test_problems(self, tmp_path, registration, code):
        root = _project(tmp_path, _hooks(registration), modules=["scheduler"])
        problems, _ = validate_code(root)
        assert _codes(problems) == [code], problems
        assert problems[0].file == "main.py"
        assert problems[0].path == "2"

    def test_suggestion(self, tmp_path):
        root = _project(tmp_path, _hooks('kirak.on("posts").hook("after_creat")(f)'))
        problems, _ = validate_code(root)
        assert "Did you mean 'after_create'?" in problems[0].message

    def test_crud_event_on_a_module_points_to_kirak_on(self, tmp_path):
        root = _project(tmp_path, _hooks('kirak.auth.hook("after_fetch")(f)'))
        problems, _ = validate_code(root)
        assert 'kirak.on("<model>")' in problems[0].message

    def test_decorator_without_event(self, tmp_path):
        root = _project(tmp_path, _hooks('''
            @kirak.on("posts").hook
            async def a(result):
                return result

            @kirak.on("posts")
            async def b(result):
                return result
        '''))
        problems, _ = validate_code(root)
        assert _codes(problems) == ["hook_decorator_incomplete", "hook_decorator_incomplete"]

    def test_registered_at_import(self, tmp_path):
        root = _project(tmp_path, {"main.py": '''
            @kirak.on("posts").hook("after_create")
            async def a(result):
                return result
        '''})
        problems, _ = validate_code(root)
        assert _codes(problems) == ["hook_outside_on_kirak_ready"]
        assert problems[0].severity == "warning"

    def test_hook_class(self, tmp_path):
        root = _project(tmp_path, {"hooks/posts.py": '''
            class PostHooks:
                @classmethod
                def register(cls, kirak):
                    @kirak.on("posts").hook("after_craete")
                    async def a(result):
                        return result
        '''})
        problems, _ = validate_code(root)
        assert _codes(problems) == ["hook_unknown_event"]
        assert problems[0].file == "hooks/posts.py"

    def test_computed_names_are_not_checked(self, tmp_path):
        root = _project(tmp_path, _hooks('''
            for model in ("posts", "nope"):
                kirak.on(model).hook("after_create")(f)
            kirak.on("posts").hook(EVENT)(f)
        '''))
        problems, not_checked = validate_code(root)
        assert problems == []
        assert [item["reason"] for item in not_checked] == [
            "hook model is not a string literal", "hook event is not a string literal",
        ]
        assert not_checked[0]["file"] == "main.py"

    def test_unrelated_hook_calls_are_ignored(self, tmp_path):
        root = _project(tmp_path, {"main.py": '''
            import pluggy
            pm.hook("anything")
            session.hook("response")
        '''})
        problems, _ = validate_code(root)
        assert "hook_unknown_event" not in _codes(problems)

    def test_module_models_count_when_enabled(self, tmp_path):
        files = _hooks('kirak.on("transactions").hook("after_create")(f)')
        assert _codes(validate_code(_project(tmp_path / "a", files))[0]) == ["hook_unknown_model"]
        assert validate_code(_project(tmp_path / "b", files, modules=["payments"]))[0] == []


class TestNeverRuns:
    def test_code_is_not_executed(self, tmp_path):
        marker = tmp_path / "ran"
        root = _project(tmp_path, {"main.py": f'''
            from pathlib import Path
            Path({str(marker)!r}).write_text("ran")
            raise SystemExit(1)
        '''})
        problems, _ = validate_code(root)
        assert problems == []
        assert not marker.exists()


class TestFiles:
    def test_syntax_error(self, tmp_path):
        root = _project(tmp_path, {"main.py": "def broken(:\n    pass\n"})
        problems, _ = validate_code(root)
        assert _codes(problems) == ["python_syntax_error"]
        assert (problems[0].file, problems[0].path) == ("main.py", "1")

    def test_skipped_directories(self, tmp_path):
        bad = "def broken(:\n"
        root = _project(tmp_path, {
            "tests/test_x.py": bad, ".git/x.py": bad, "node_modules/x.py": bad, "__pycache__/x.py": bad,
            "myvenv/lib/x.py": bad, "myvenv/pyvenv.cfg": "home = /usr\n",
            "condaenv/lib/x.py": bad, "condaenv/conda-meta/history": "",
            "projects/other/main.py": bad, "projects/other/kirak.json": "{}",
        })
        assert validate_code(root)[0] == []


class TestImports:
    def test_valid_imports(self, tmp_path):
        root = _project(tmp_path, {
            "main.py": '''
                from __future__ import annotations
                import os, json
                import kirak
                from kirak import create_kirak_app
                from kirak.core import CrudEngine
                from kirak.ai import KirakAgent
                from kirak.core.problems import Problem
                from kirak.validation import code
                from app.hooks import register_hooks
                from app import hooks
                import app.hooks
                try:
                    import surely_missing_package_xyz
                except ImportError:
                    pass
            ''',
            "app/__init__.py": "",
            "app/hooks.py": '''
                from .util import helper
                from . import util
                def register_hooks(kirak):
                    pass
            ''',
            "app/util.py": "def helper():\n    pass\n",
        })
        assert validate_code(root)[0] == []

    @pytest.mark.parametrize("line,code", [
        ("from kirak import no_such_name", "import_not_found"),
        ("from kirak.core import no_such_name", "import_not_found"),
        ("from kirak.no_such_module import x", "import_not_found"),
        ("import kirak.no_such_module", "import_not_found"),
        ("from app.hooks import missing", "import_not_found"),
        ("from app.nothing import x", "import_not_found"),
        ("from .nothing import x", "import_not_found"),
        ("import surely_missing_package_xyz", "import_not_installed"),
    ])
    def test_problems(self, tmp_path, line, code):
        root = _project(tmp_path, {
            "main.py": line + "\n", "app/__init__.py": "", "app/hooks.py": "def register_hooks(k):\n    pass\n",
        })
        problems, _ = validate_code(root)
        assert _codes(problems) == [code], problems
        assert problems[0].severity == ("warning" if code == "import_not_installed" else "error")

    def test_src_package_imports(self, tmp_path):
        """The kirak new layout: src is a package imported from the project root."""
        root = _project(tmp_path, {
            "main.py": "from src import register\n",
            "src/__init__.py": "from src import hooks\nfrom src.hooks import register as register_hooks\n"
                               "from . import hooks as same\n\n\ndef register(kirak):\n    hooks.register(kirak)\n",
            "src/hooks.py": "def register(kirak):\n    pass\n",
        })
        assert validate_code(root)[0] == []

    @pytest.mark.parametrize("importer,line", [
        ("src/__init__.py", "from hooks import register"),
        ("src/__init__.py", "import hooks"),
        ("main.py", "from hooks import register"),
    ])
    def test_project_modules_are_imported_from_the_project_root(self, tmp_path, importer, line):
        # Only the project root is on the import path when the app runs: `hooks` next to
        # src/__init__.py or inside src/ raises ModuleNotFoundError there.
        files = {"src/__init__.py": "", "src/hooks.py": "def register(kirak):\n    pass\n"}
        files[importer] = line + "\n"
        problems, _ = validate_code(_project(tmp_path, files))
        assert [(p.code, p.file, p.severity) for p in problems] == [("import_not_found", importer, "error")]
        assert "src.hooks" in problems[0].message

    def test_missing_package_is_reported_once(self, tmp_path):
        root = _project(tmp_path, {
            "main.py": "import surely_missing_package_xyz\n",
            "other.py": "from surely_missing_package_xyz import a\n",
        })
        problems, _ = validate_code(root)
        assert [(p.code, p.file) for p in problems] == [("import_not_installed", "main.py")]

    def test_module_getattr_allows_any_name(self, tmp_path):
        root = _project(tmp_path, {
            "main.py": "from lazy import anything\n",
            "lazy.py": "def __getattr__(name):\n    return name\n",
        })
        assert validate_code(root)[0] == []


class TestRoutes:
    def _main(self, routes, manifest=None, modules=None, tmp_path=None):
        source = "from kirak import create_kirak_app\napp = create_kirak_app(models_path='./models/')\n" + routes
        return _project(tmp_path, {"main.py": source}, modules=modules, manifest=manifest)

    @pytest.mark.parametrize("route,code", [
        ('@app.get("/posts/fetch")', "route_overrides_kirak"),
        ('@app.get("/{model}/fetch")', "route_overrides_kirak"),
        ('@app.post("/graphql")', "route_overrides_kirak"),
        ('@app.get("/docs")', "route_overrides_kirak"),
        ('@app.get("/auth/whoami")', "route_under_kirak_prefix"),
        ('@app.get("/storage/list")', "route_under_kirak_prefix"),
        ('@app.api_route("/posts/update", methods=["PUT"])', "route_overrides_kirak"),
    ])
    def test_problems(self, tmp_path, route, code):
        root = self._main(f"{route}\nasync def handler():\n    pass\n", modules=["storage"], tmp_path=tmp_path)
        problems, _ = validate_code(root)
        assert _codes(problems) == [code], problems
        assert problems[0].severity == "warning"

    @pytest.mark.parametrize("route", [
        '@app.get("/health")',
        '@app.post("/posts/fetch")',
        '@app.get("/reports/fetch")',
        '@app.get("/payments/x")',
    ])
    def test_no_clash(self, tmp_path, route):
        root = self._main(f"{route}\nasync def handler():\n    pass\n", tmp_path=tmp_path)
        assert validate_code(root)[0] == []

    def test_prefixes_from_kirak_json(self, tmp_path):
        root = self._main('@app.get("/api/posts/fetch")\nasync def h():\n    pass\n'
                          '@app.get("/posts/fetch")\nasync def g():\n    pass\n',
                          manifest={"routes": {"crud_prefix": "/api"}}, tmp_path=tmp_path)
        problems, _ = validate_code(root)
        assert _codes(problems) == ["route_overrides_kirak"]
        assert problems[0].path == "3"

    def test_router_routes_are_skipped_and_computed_paths_not_checked(self, tmp_path):
        root = self._main('from fastapi import APIRouter\nrouter = APIRouter()\n'
                          '@router.get("/posts/fetch")\nasync def h():\n    pass\n'
                          'app.add_api_route(PATH, h)\n', tmp_path=tmp_path)
        problems, not_checked = validate_code(root)
        assert problems == []
        assert [item["reason"] for item in not_checked] == ["route path is not a string literal"]


class TestAsSystemInRoute:
    HEAD = ("from fastapi import APIRouter\nfrom kirak import create_kirak_app\nfrom kirak.core import context\n"
            "from kirak.core.context import as_system\n"
            "app = create_kirak_app(models_path='./models/')\nrouter = APIRouter()\n")

    @pytest.mark.parametrize("body", [
        '@app.get("/a")\nasync def a():\n    with as_system():\n        return 1\n',
        '@router.post("/b")\nasync def b():\n    with context.as_system():\n        return 1\n',
        '@app.get("/c")\nasync def c():\n    async def inner():\n        with as_system():\n            pass\n',
    ])
    def test_in_a_route_it_warns(self, tmp_path, body):
        root = _project(tmp_path, {"main.py": self.HEAD + body})
        problems, _ = validate_code(root)
        assert [(p.code, p.severity) for p in problems] == [("as_system_in_route", "warning")]

    @pytest.mark.parametrize("body", [
        'def on_kirak_ready(kirak):\n    @kirak.on("users").hook("after_create")\n    async def h(r):\n'
        '        with as_system():\n            return r\n',
        'async def job(payload):\n    with as_system():\n        pass\n',
        'with as_system():\n    pass\n',
    ])
    def test_outside_a_route_it_is_quiet(self, tmp_path, body):
        root = _project(tmp_path, {"main.py": self.HEAD + body})
        assert "as_system_in_route" not in _codes(validate_code(root)[0])


class TestCommand:
    def test_code_flag(self, tmp_path, monkeypatch):
        root = _project(tmp_path, _hooks('kirak.on("posts").hook("after_creat")(f)\n'
                                         'kirak.on(name).hook("after_create")(f)'))
        monkeypatch.chdir(root)
        result = run_cli(["validate", "--json", "--code", "--extras", "all"])
        data = result.envelope["data"]
        assert data["checked"][-1] == "code"
        code_problems = [p for p in result.envelope["problems"] if p["file"] == "main.py"]
        assert [(p["code"], p["path"]) for p in code_problems] == [("hook_unknown_event", "2")]
        assert data["not_checked"] == [{"file": "main.py", "line": 3, "reason": "hook model is not a string literal"}]
        assert result.exit_code == output.EXIT_PROBLEMS

    def test_without_flag_code_is_not_read(self, tmp_path, monkeypatch):
        root = _project(tmp_path, {"main.py": "def broken(:\n"})
        monkeypatch.chdir(root)
        result = run_cli(["validate", "--json", "--extras", "all"])
        assert "code" not in result.envelope["data"]["checked"]
        assert "not_checked" not in result.envelope["data"]
        assert "python_syntax_error" not in [p["code"] for p in result.envelope["problems"]]
