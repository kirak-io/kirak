# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The catalog's required flags against startup: an app with every module enabled starts when the environment holds
exactly the variables `kirak env` calls required, as `kirak new` generates them, and nothing else.

A variable the code needs at startup but the catalog calls optional fails here (KIRAK_AUTH_ENCRYPTION_KEYS with the
integrations module shipped that way). test_env.py checks every variable read is declared; this checks the flags.
The app runs in a process of its own, so no variable of this one leaks in."""
import json
import os
import subprocess
import sys

from kirak.catalog import specs

POSTS = {"table": "posts", "schema": {"title": {"type": "string"}}, "access": {"fetch": [{"role": "guest"}]}}
AGENT = {"name": "helper", "model": "openai:gpt-4o", "fallback_model": "anthropic:claude-haiku-5-5",
         "instructions": "Be brief."}
MANIFEST = {
    "version": "1.0.0", "title": "every module",
    "database": {"type": "sqlite", "name": "app.db"},
    "modules": sorted(m.name for m in specs.MODULES if not m.always_enabled),
    "ai": {"default_model": "google:gemini-3.5-flash-lite"},
    "integrations": {"providers": {
        "github": {"type": "oauth2", "profile": "github", "client_id": "Iv1.test"},
        "weather": {"type": "api_key", "base_url": "https://api.weather.example", "key_owner": "app"},
    }},
    "notifications": {"email": {"default_provider": "mail",
                                "providers": {"mail": {"type": "smtp", "smtp_host": "localhost"}}}},
    "payments": {"default_provider": "stripe", "providers": {"stripe": {"type": "stripe"}}},
    "scheduler": {"default_provider": "db", "providers": {"db": {"type": "database", "poll_interval": 1}}},
    "storage": {"default_provider": "files", "providers": {"files": {"type": "local"}}},
    "vector": {"embedding": {"default_provider": "emb", "providers": {
        "emb": {"type": "openai", "model": "text-embedding-3-small"}}}},
}

# Only the required variables, each as `kirak new` writes it; the tables of the enabled modules (startup checks
# the scheduler's); then start the app (lifespan included).
CHILD = """
import json, os, sqlite3
from pathlib import Path
import kirak
from kirak.catalog import specs
from kirak.catalog.env import development_value, env_requirements
from kirak.cli.ddl import generate_create_table
models = json.loads(Path("models/posts.json").read_text())
models = {"posts": models}
for module in specs.MODULES:
    if module.models_file:
        models.update(json.loads((Path(kirak.__file__).parent / module.models_file).read_text()))
db = sqlite3.connect("app.db")
for name, model in models.items():
    for statement in generate_create_table(name, model, "sqlite").split(";\\n"):
        if statement.strip():
            db.execute(statement)
db.commit()
db.close()
variables, _ = env_requirements(Path("."))
required = sorted(v["name"] for v in variables if v["required"])
for variable in variables:
    if variable["required"]:
        os.environ[variable["name"]] = development_value(variable)
print("REQUIRED " + " ".join(required), flush=True)
from fastapi.testclient import TestClient
from kirak.kirak_instance import create_kirak_app
app = create_kirak_app(models_path="./models/")
with TestClient(app, raise_server_exceptions=False):
    pass
print("STARTED", flush=True)
"""

# Read by Kirak or a provider SDK; none may come from the test runner's environment.
_STRIPPED = ("KIRAK_", "SOCIAL_AUTH_", "OPENAI_", "ANTHROPIC_", "GOOGLE_", "GEMINI_", "AWS_BEARER_TOKEN_",
             "DB_PASSWORD")


def _project(root):
    (root / "models").mkdir()
    (root / "models" / "posts.json").write_text(json.dumps(POSTS), encoding="utf-8")
    (root / "agents").mkdir()
    (root / "agents" / "helper.json").write_text(json.dumps(AGENT), encoding="utf-8")
    (root / "kirak.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    return root


def test_every_module_starts_with_only_the_required_variables(tmp_path):
    root = _project(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(_STRIPPED)}
    done = subprocess.run([sys.executable, "-c", CHILD], cwd=root, capture_output=True, text=True, env=env,
                          timeout=180)
    assert done.returncode == 0 and "STARTED" in done.stdout, done.stderr[-3000:]
    required = set(done.stdout.split("REQUIRED ", 1)[1].splitlines()[0].split())
    # The project exercises the cases startup checks: the keyring, a provider secret, an agent's models and
    # ai.default_model, an integration's secrets.
    assert {"KIRAK_AUTH_JWT_SECRET_KEY", "KIRAK_AUTH_VERIFICATION_KEY", "KIRAK_AUTH_ENCRYPTION_KEYS",
            "KIRAK_PAYMENT_STRIPE_SECRET_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY",
            "KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET", "KIRAK_INTEGRATION_WEATHER_API_KEY"} <= required
