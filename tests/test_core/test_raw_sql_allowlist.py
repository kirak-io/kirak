# SPDX-License-Identifier: Apache-2.0
"""Only these files may run SQL. Everything else goes through the model operations
(kirak.fetch / create / update ..., kirak.graphql()), so access rules, row conditions, field
rules, hooks and cache invalidation always apply. A new file that runs SQL fails this test:
use the model operations, or add the file here with the reason it cannot."""
import ast
from pathlib import Path

PACKAGE = Path(__file__).parents[2] / "kirak"

# A call to .execute / .executemany / .executescript with arguments. Redis pipelines call
# .execute() without arguments, so they do not count.
_SQL_CALLS = ("execute", "executemany", "executescript")

ALLOWED = {
    # The database layer: drivers and the model operations themselves.
    "core/database/drivers/mysql.py": "MySQL driver",
    "core/database/drivers/postgres.py": "PostgreSQL driver",
    "core/database/drivers/sqlite.py": "SQLite driver",
    "core/operations/count.py": "model operation",
    "core/operations/create.py": "model operation",
    "core/operations/delete.py": "model operation",
    "core/operations/destroy.py": "model operation",
    "core/operations/exists.py": "model operation",
    "core/operations/fetch.py": "model operation",
    "core/operations/graphql.py": "model operation",
    "core/operations/restore.py": "model operation",
    "core/utils/row_check.py": "model operations: a write's new values against its row rule",
    "core/utils/tenant_rows.py": "model operations: the tenants of the rows a write's relationships point at",
    "core/operations/search.py": "model operation",
    "core/operations/update.py": "model operation",
    "core/operations/upsert.py": "model operation",
    # Infrastructure.
    "cli/runner.py": "kirak db: migrations and reset run DDL",
    "monitoring/storage.py": "monitoring's own SQLite store, not the app database",
    "cli/mcp_dev/live.py": "reads monitoring's SQLite store (read-only)",
    # Public raw-SQL APIs, for app code that knowingly bypasses the model operations.
    "core/base_module.py": "BaseModule.execute_query()",
    "kirak_instance.py": "Kirak.execute_query() / execute_many()",
    # Intentional exceptions: the model operations cannot express them.
    "core/utils/rate_limit.py": "DB rate limiter: one atomic upsert per request, with a CASE that starts a new window",
    "scheduler/backends/database.py": "job queue: claims a job with a row lock (FOR UPDATE SKIP LOCKED)",
}


def _files_running_sql():
    found = {}
    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        lines = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in _SQL_CALLS and node.args
        ]
        if lines:
            found[path.relative_to(PACKAGE).as_posix()] = sorted(lines)
    return found


def test_only_allowed_files_run_sql():
    unexpected = {f: lines for f, lines in _files_running_sql().items() if f not in ALLOWED}
    assert not unexpected, (
        "These files run SQL outside the model operations (file: lines). Use kirak.fetch / "
        f"create / update ... or kirak.graphql(), or add the file to ALLOWED with the reason: {unexpected}"
    )


def test_the_allow_list_has_no_stale_entries():
    running = _files_running_sql()
    assert [f for f in ALLOWED if f not in running] == []
