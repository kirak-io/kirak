# SPDX-License-Identifier: Apache-2.0
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from kirak.cli.deploy import allowlist
from kirak.cli.deploy.allowlist import is_allowed
from kirak.cli.deploy.bundler import build_bundle, discard_bundle


def make_project(root: Path, files: dict) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _bundled(root: Path) -> set:
    return {path.relative_to(root).as_posix() for path in allowlist.bundled_files(root)}


def test_is_allowed_hooks_py(tmp_path):
    assert is_allowed(tmp_path / "hooks" / "my_hook.py", tmp_path)


def test_is_allowed_kirak_json(tmp_path):
    assert is_allowed(tmp_path / "kirak.json", tmp_path)


def test_is_allowed_models_json(tmp_path):
    assert is_allowed(tmp_path / "models" / "posts.json", tmp_path)


def test_is_allowed_integration_profiles(tmp_path):
    """A project's own profiles (integrations/<name>.json) were left out of the bundle, so a
    deployed app that names one failed to start."""
    assert is_allowed(tmp_path / "integrations" / "acme.json", tmp_path)


def test_is_allowed_code_and_text_at_any_depth(tmp_path):
    """A helper module or a file the code reads was left out, so the deployed app broke."""
    for rel in ("utils.py", "lib/helpers/text.py", "hooks/sub/x.py", "data/countries.json",
                "templates/welcome.html", "prompts/system.md", "README.md", "docs/AGENTS.md",
                "notes.txt", "pyproject.toml", ".github/workflows/ci.yml", "static/site.css",
                "tests/test_app.py", "assets/notifications/templates/email/welcome.py",
                "migrations/0001.sql"):
        assert is_allowed(tmp_path / rel, tmp_path), rel


def test_is_allowed_project_dotfiles(tmp_path):
    for rel in (".gitignore", ".dockerignore", ".gitattributes", ".editorconfig", "Dockerfile"):
        assert is_allowed(tmp_path / rel, tmp_path), rel


def test_is_allowed_binary_and_compiled_files_excluded(tmp_path):
    for rel in ("hooks/x.pyc", "x.pyo", "logo.png", "data.db", "archive.zip", "lib.so", "notes"):
        assert not is_allowed(tmp_path / rel, tmp_path), rel


def test_is_allowed_local_folders_excluded(tmp_path):
    for rel in (".git/config", "node_modules/pkg/index.js", "venv/lib/x.py", "logs/app.json",
                ".pytest_cache/README.md", "hooks/__pycache__/x.py", "demo.egg-info/SOURCES.txt",
                "src/demo.egg-info/top_level.txt"):
        assert not is_allowed(tmp_path / rel, tmp_path), rel


def test_is_allowed_env_variants_excluded(tmp_path):
    for rel in (".env.local", ".env.production", "sub/.env", "sub/kirak.local.json"):
        assert not is_allowed(tmp_path / rel, tmp_path), rel


def test_is_allowed_agents_json(tmp_path):
    assert is_allowed(tmp_path / "agents" / "support.json", tmp_path)


def test_is_allowed_main_py(tmp_path):
    assert is_allowed(tmp_path / "main.py", tmp_path)


def test_is_allowed_requirements_txt(tmp_path):
    assert is_allowed(tmp_path / "requirements.txt", tmp_path)


def test_is_allowed_project_doc_and_agent_files(tmp_path):
    for name in ("KIRAK.md", "AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        assert is_allowed(tmp_path / name, tmp_path)


def test_is_allowed_kirak_folder_but_not_deploy_credentials(tmp_path):
    for rel in (".kirak/spec.json", ".kirak/admin.json", ".kirak/model.schema.json", ".kirak/project.json"):
        assert is_allowed(tmp_path / rel, tmp_path), rel
    assert not is_allowed(tmp_path / ".kirak" / "deploy.json", tmp_path)


def test_is_allowed_env_excluded(tmp_path):
    assert not is_allowed(tmp_path / ".env", tmp_path)


def test_is_allowed_venv_excluded(tmp_path):
    assert not is_allowed(tmp_path / ".venv" / "lib" / "python3.11" / "foo.py", tmp_path)


def test_is_allowed_pycache_excluded(tmp_path):
    assert not is_allowed(tmp_path / "__pycache__" / "foo.cpython-311.pyc", tmp_path)


def test_build_bundle_creates_tarball(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": '{"name": "test"}', "hooks/hook.py": "pass"})
    tarball, _manifest, _problems = build_bundle(root)
    assert tarball.exists()


def test_build_bundle_contains_allowed_files(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": '{"name": "test"}', "hooks/hook.py": "pass"})
    tarball, _manifest, _problems = build_bundle(root)
    with tarfile.open(tarball) as tar:
        names = tar.getnames()
    assert "kirak.json" in names
    assert "hooks/hook.py" in names
    assert "manifest.json" in names


def test_build_bundle_manifest_format(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}"})
    _tarball, manifest, _problems = build_bundle(root)
    assert manifest["format"] == "kirak-bundle-v1"


def test_build_bundle_hash_is_64_char_hex(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}"})
    _tarball, manifest, _problems = build_bundle(root)
    h = manifest["bundle_hash"]
    assert len(h) == 64
    assert all(c in "0123456789abcdef" for c in h)


def test_build_bundle_reproducible(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": '{"name": "test"}', "hooks/hook.py": "pass"})
    _, m1, _ = build_bundle(root)
    _, m2, _ = build_bundle(root)
    assert m1["bundle_hash"] == m2["bundle_hash"]


def test_build_bundle_includes_main_py(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}", "main.py": "# entry"})
    tarball, manifest, _problems = build_bundle(root)
    assert "main.py" in manifest["files"]
    with tarfile.open(tarball) as tar:
        assert "main.py" in tar.getnames()


def test_build_bundle_includes_requirements_txt(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}", "requirements.txt": "fastapi"})
    tarball, manifest, _problems = build_bundle(root)
    assert "requirements.txt" in manifest["files"]
    with tarfile.open(tarball) as tar:
        assert "requirements.txt" in tar.getnames()


def test_build_bundle_manifest_posix_paths(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}", "hooks/hook.py": "pass"})
    _tarball, manifest, _problems = build_bundle(root)
    for key in manifest["files"]:
        assert "\\" not in key


def test_build_bundle_sends_helpers_and_warns_about_nothing(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}", "utils.py": "X = 1", "data/words.txt": "a",
                        "hooks/__pycache__/x.cpython-311.pyc": "", "logo.png": ""})
    _tarball, manifest, problems = build_bundle(root)
    assert set(manifest["files"]) == {"kirak.json", "utils.py", "data/words.txt"}
    assert problems == []


def test_build_bundle_excludes_env(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}", ".env": "SECRET=x"})
    tarball, manifest, _problems = build_bundle(root)
    assert ".env" not in manifest["files"]
    with tarfile.open(tarball) as tar:
        assert ".env" not in tar.getnames()


def test_bundled_files_never_enters_excluded_folders(tmp_path, monkeypatch):
    """Every file of a virtual environment was checked before it was left out: 19 s for 8,000 files."""
    make_project(tmp_path, {"main.py": "", "src/app.py": "", ".venv/lib/a.py": "", ".git/hooks/b.py": "",
                            "src/node_modules/pkg/c.py": ""})
    checked = []
    name_rule = allowlist._is_sent_path

    def record(rel):
        checked.append(rel.as_posix())
        return name_rule(rel)

    monkeypatch.setattr(allowlist, "_is_sent_path", record)
    assert _bundled(tmp_path) == {"main.py", "src/app.py"}
    assert set(checked) == {"main.py", "src/app.py"}


def test_build_bundle_resolves_only_files_it_may_send(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    make_project(root, {"main.py": "", "logo.png": "", ".venv/lib/a.py": ""})
    resolved = []
    resolve = Path.resolve

    def record(path, *args, **kwargs):
        resolved.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", record)
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"main.py"}
    assert root / "main.py" in resolved
    assert root / "logo.png" not in resolved
    assert root / ".venv" / "lib" / "a.py" not in resolved


def test_build_bundle_leaves_out_nested_excluded_folders(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"src/app.py": "", "src/__pycache__/x.py": "", "src/logs/run.json": "{}"})
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"src/app.py"}


def test_build_bundle_file_named_like_an_excluded_folder(tmp_path):
    """Only folders are left out by these names; a file goes by its suffix, and these have none."""
    root = tmp_path / "proj"
    make_project(root, {"main.py": "", "venv": "", "src/logs": "", "src/logs.py": ""})
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"main.py", "src/logs.py"}


@pytest.mark.parametrize("marker", ["pyvenv.cfg", "conda-meta/history"])
def test_bundled_files_never_enters_a_virtual_environment(tmp_path, monkeypatch, marker):
    """Only .venv and venv were left out: an environment of another name was read and sent."""
    make_project(tmp_path, {"main.py": "", f"env/{marker}": "", "env/lib/a.py": "",
                            f"tools/myenv/{marker}": "", "tools/myenv/lib/b.py": "", "tools/c.py": ""})
    checked = []
    name_rule = allowlist._is_sent_path

    def record(rel):
        checked.append(rel.as_posix())
        return name_rule(rel)

    monkeypatch.setattr(allowlist, "_is_sent_path", record)
    assert _bundled(tmp_path) == {"main.py", "tools/c.py"}
    assert set(checked) == {"main.py", "tools/c.py"}


def test_build_bundle_sends_a_code_folder_named_env(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"main.py": "", "env/settings.py": ""})
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"main.py", "env/settings.py"}


@pytest.mark.parametrize("marker", ["pyvenv.cfg", "conda-meta/history.json"])
def test_build_bundle_virtual_environment_marker_in_the_project_folder(tmp_path, marker):
    """The project folder is never taken for a virtual environment, whatever it holds."""
    root = tmp_path / "proj"
    make_project(root, {"main.py": "", "lib/a.py": "", marker: ""})
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"main.py", "lib/a.py", marker}


def test_is_allowed_rejects_kirak_temp_files(tmp_path):
    # An interrupted deploy-state write leaves a temp file that holds the claim token
    for rel in [".kirak/deploy.json.k3j2.tmp", ".kirak/admin.json.tmp"]:
        assert not is_allowed(tmp_path / rel, tmp_path), rel


def _link_dir(link, target):
    """A directory link that needs no extra privilege: a junction on Windows, a symlink elsewhere."""
    if os.name == "nt":
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if result.returncode != 0:
            pytest.skip("cannot create a directory junction on this platform")
        return
    link.symlink_to(target, target_is_directory=True)


def test_is_allowed_rejects_file_reached_through_link_outside_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir()
    _link_dir(root / "linked", outside)
    assert not is_allowed(root / "linked" / "secret.py", root)


def test_build_bundle_leaves_out_files_reached_through_link_outside_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")
    root = tmp_path / "proj"
    make_project(root, {"main.py": "app = 1\n"})
    _link_dir(root / "linked", outside)
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"main.py"}


def test_build_bundle_link_to_a_folder_inside_the_project(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"lib/a.py": ""})
    _link_dir(root / "linked", root / "lib")
    _, manifest, _ = build_bundle(root)
    # A junction is entered; a symlink to a folder is not
    expected = {"lib/a.py", "linked/a.py"} if os.name == "nt" else {"lib/a.py"}
    assert set(manifest["files"]) == expected


def test_build_bundle_leaves_out_a_dangling_link(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"main.py": ""})
    target = root / "gone"
    target.mkdir()
    _link_dir(root / "x.py", target)
    target.rmdir()
    _, manifest, _ = build_bundle(root)
    assert set(manifest["files"]) == {"main.py"}


def test_a_discarded_bundle_leaves_no_temp_folder(tmp_path):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}"})
    tarball, _, _ = build_bundle(root)
    discard_bundle(tarball)
    assert not tarball.parent.exists()


def test_a_bundle_that_cannot_be_written_leaves_no_temp_folder(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    make_project(root, {"kirak.json": "{}"})
    work = tmp_path / "work"
    work.mkdir()

    def disk_full(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("tempfile.mkdtemp", lambda: str(work))
    monkeypatch.setattr("tarfile.open", disk_full)
    with pytest.raises(OSError):
        build_bundle(root)
    assert not work.exists()


def test_bundled_files_leaves_out_packaging_metadata(tmp_path):
    """pip install -e . makes it; the .gitignore of `kirak new` lists it."""
    (tmp_path / "main.py").write_text("x = 1", encoding="utf-8")
    (tmp_path / "demo.egg-info").mkdir()
    (tmp_path / "demo.egg-info" / "SOURCES.txt").write_text("main.py", encoding="utf-8")
    assert allowlist.bundled_files(tmp_path) == [tmp_path / "main.py"]
