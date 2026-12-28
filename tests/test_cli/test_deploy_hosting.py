# SPDX-License-Identifier: Apache-2.0
"""The credentials of the customer's own cloud are masked wherever the CLI finds them."""
import pytest

from kirak.cli.deploy import hosting

AWS = {"KIRAK_HOSTING_AWS_ACCESS_KEY": "AKIAEXAMPLE0000", "KIRAK_HOSTING_AWS_SECRET_KEY": "wJalrXUtnFEMI-secret-value"}
@pytest.fixture
def clean_env(monkeypatch):
    import os

    for name in [name for name in os.environ if name.startswith(hosting.PREFIX)]:
        monkeypatch.delenv(name, raising=False)


def _project(tmp_path, env_lines=""):
    (tmp_path / "kirak.json").write_text('{"name": "test"}')
    (tmp_path / ".env").write_text(env_lines)
    return tmp_path


def test_the_credentials_are_masked_in_output_whatever_their_names_look_like(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("KIRAK_HOSTING_GCP_SERVICE_ACCOUNT_JSON", '{"private_key": "very-long-private-key-material"}')
    for name, value in AWS.items():
        monkeypatch.setenv(name, value)
    masked = hosting.redactor(_project(tmp_path)).mask(
        'failed: {"private_key": "very-long-private-key-material"} and wJalrXUtnFEMI-secret-value')

    assert "very-long-private-key-material" not in masked and "wJalrXUtnFEMI-secret-value" not in masked


def test_every_hosting_variable_is_masked_even_of_a_cloud_the_cli_never_heard_of(clean_env, monkeypatch, tmp_path):
    """Masked by the KIRAK_HOSTING_ prefix, so a cloud Studio adds is covered with no change here."""
    monkeypatch.setenv("KIRAK_HOSTING_RACKSPACE_USERNAME", "acct-user-name-1234")
    monkeypatch.setenv("KIRAK_HOSTING_AZURE_TENANT_ID", "tenant-0000-1111-2222")

    masked = hosting.redactor(_project(tmp_path)).mask("acct-user-name-1234 / tenant-0000-1111-2222")

    assert "acct-user-name-1234" not in masked and "tenant-0000-1111-2222" not in masked
