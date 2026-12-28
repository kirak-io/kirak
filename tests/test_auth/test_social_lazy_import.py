# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The social sign-in stack (social-core, requests, oauthlib, ...) costs every app
startup memory, and a free Worker has 128 MB. It is imported only by an app that names a social
provider. Each case runs in a fresh interpreter, so imports made by other tests cannot hide one."""
import json
import os
import subprocess
import sys

SOCIAL_STACK = ("social_core", "requests", "oauthlib", "kirak.auth.operations.social_login")

PROBE = """
import json, sys
from kirak.core import runtime
from kirak.kirak_instance import create_kirak_app
runtime.set_build_at_import()
app = create_kirak_app(models_path="./models/")
print(json.dumps(sorted(name for name in sys.modules if name.startswith(%r))))
""" % (SOCIAL_STACK,)


def _loaded(tmp_path, auth: dict, env: dict) -> list:
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "lazy social", "modules": [], "base_url": "https://app.example.com",
        "database": {"type": "sqlite", "name": "app.db"}, "auth": auth,
    }), encoding="utf-8")
    (tmp_path / "models").mkdir(exist_ok=True)
    environment = {**{k: v for k, v in os.environ.items() if not k.startswith("KIRAK_")},
                   "KIRAK_AUTH_JWT_SECRET_KEY": "test-only-" + "0" * 54, **env}
    done = subprocess.run([sys.executable, "-c", PROBE], cwd=tmp_path, env=environment,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_an_app_without_social_providers_does_not_import_the_social_stack(tmp_path):
    assert _loaded(tmp_path, {}, {}) == []


def test_an_app_with_a_social_provider_still_loads_it(tmp_path):
    loaded = _loaded(tmp_path, {"social_providers": ["github"], "social": {"github": {"client_id": "id"}}},
                     {"KIRAK_AUTH_GITHUB_SECRET": "secret", "SOCIAL_AUTH_GITHUB_SECRET": "secret"})
    assert "social_core" in loaded
