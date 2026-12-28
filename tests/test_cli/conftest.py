# SPDX-License-Identifier: Apache-2.0
"""CLI tests never touch this machine's Kirak config or start a login with a real Studio."""
import pytest


@pytest.fixture(autouse=True)
def _private_config(tmp_path, monkeypatch):
    from kirak.cli.auth import token_store
    from kirak.cli.deploy import machine_preview

    config = tmp_path / "_kirak_config" / "credentials.json"
    monkeypatch.setattr(token_store, "_config_path", lambda: config)
    # A deploy without a login starts the login its claim approves: no Studio is there in a test
    monkeypatch.setattr(machine_preview, "start_claim_login", lambda studio_url: None)
    monkeypatch.setattr(machine_preview, "finish_claim_login", lambda studio_url, on_request=None: None)
