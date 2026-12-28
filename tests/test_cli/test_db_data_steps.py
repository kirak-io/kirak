# SPDX-License-Identifier: Apache-2.0
"""Data steps for Kirak's own tables: the rules that decide when a step is copied into a migration."""
from kirak.cli.migration_diff import _applied_data_steps, _data_steps, _with_data_steps

# auth_mfa as it was before a change: one row per user, the backup codes in a column
OLD_AUTH_MFA = {
    "table": "auth_mfa",
    "schema": {
        "user_id": {"type": "integer", "required": True, "unique": True},
        "totp_secret": {"type": "text"},
        "backup_codes": {"type": "text"},
        "is_enabled": {"type": "boolean", "required": True, "default": False},
        "key_id": {"type": "string", "max_length": 8},
    },
}


def test_a_step_already_in_migrations_is_not_copied_again(tmp_path, monkeypatch):
    from kirak.cli import migration_diff

    monkeypatch.setattr(migration_diff, "_BUILTIN_MIGRATIONS_DIR", tmp_path / "builtin")
    (tmp_path / "builtin" / "auth_mfa").mkdir(parents=True)
    (tmp_path / "builtin" / "auth_mfa" / "0001_authenticators.sql").write_text("-- BEGIN:SQLITE\nSELECT 1;\n-- END:SQLITE\n")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    old = {"auth_mfa": OLD_AUTH_MFA}
    new = {"auth_mfa": {**OLD_AUTH_MFA, "schema": {"user_id": {"type": "integer"}}}}

    assert [step for step, _ in _data_steps(old, new, {"auth_mfa": {}}, migrations)] == ["auth_mfa/0001_authenticators"]

    # CRLF, as Windows writes the file
    (migrations / "20260101000000_lt322.sql").write_bytes(
        b"-- Kirak Migration: 20260101000000_lt322\r\n-- + DATA STEP: auth_mfa/0001_authenticators\r\n")
    assert _applied_data_steps(migrations) == {"auth_mfa/0001_authenticators"}
    assert _data_steps(old, new, {"auth_mfa": {}}, migrations) == []


def test_a_new_kirak_table_has_no_data_to_move(tmp_path, monkeypatch):
    from kirak.cli import migration_diff

    monkeypatch.setattr(migration_diff, "_BUILTIN_MIGRATIONS_DIR", tmp_path / "builtin")
    (tmp_path / "builtin" / "auth_mfa").mkdir(parents=True)
    (tmp_path / "builtin" / "auth_mfa" / "0001_authenticators.sql").write_text("-- BEGIN:SQLITE\nSELECT 1;\n-- END:SQLITE\n")
    migrations = tmp_path / "migrations"
    migrations.mkdir()

    assert _data_steps({}, {"auth_mfa": OLD_AUTH_MFA}, {"auth_mfa": {}}, migrations) == []


def test_a_data_step_on_an_app_table_is_not_copied(tmp_path, monkeypatch):
    from kirak.cli import migration_diff

    monkeypatch.setattr(migration_diff, "_BUILTIN_MIGRATIONS_DIR", tmp_path / "builtin")
    (tmp_path / "builtin" / "auth_mfa").mkdir(parents=True)
    (tmp_path / "builtin" / "auth_mfa" / "0001_authenticators.sql").write_text("-- BEGIN:SQLITE\nSELECT 1;\n-- END:SQLITE\n")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    old = {"auth_mfa": OLD_AUTH_MFA}
    new = {"auth_mfa": {**OLD_AUTH_MFA, "schema": {"user_id": {"type": "integer"}}}}

    assert _data_steps(old, new, {}, migrations) == []


def test_data_steps_go_after_the_active_statements_and_before_the_commented_ones():
    statements = ["CREATE TABLE t ();", "-- ALTER TABLE t DROP COLUMN c;  -- DESTRUCTIVE: uncomment to apply"]

    assert _with_data_steps(statements, ["UPDATE t SET c = 1;"]) == [
        "CREATE TABLE t ();", "UPDATE t SET c = 1;", "-- ALTER TABLE t DROP COLUMN c;  -- DESTRUCTIVE: uncomment to apply"]
    assert _with_data_steps(statements, []) is statements
