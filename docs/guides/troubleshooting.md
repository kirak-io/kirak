# Troubleshooting

Common errors, root causes, and verified fixes across the Kirak runtime.

---

## Quick Navigation

* [Startup Errors](#startup-errors)
* [Authentication Errors](#authentication-errors)
* [Database & Migration Errors](#database-and-migration-errors)
* [Hook Errors](#hook-errors)
* [Storage Errors](#storage-errors)
* [Scheduler Errors](#scheduler-errors)
* [MCP Errors](#mcp-errors)
* [Deploy Errors](#deploy-errors)

---

## Startup Errors

### Container stops with exit code 0 right after starting

* **Root Cause:** Uvicorn was started with `--workers N` (where N > 1). When child workers fail during boot, Uvicorn logs the error and exits with code 0 instead of propagating a crash code.
* **Fix:** In containerized environments, run **one Uvicorn process per container** (`uvicorn main:app --host 0.0.0.0 --port 8000`), or run under Gunicorn (`gunicorn -k uvicorn.workers.UvicornWorker`). Both exit with **code 3** on boot failure, allowing orchestrators to detect the crash.

---

### `ValueError: KIRAK_AUTH_JWT_SECRET_KEY must be at least 32 bytes`

* **Root Cause:** The JWT signing secret is missing or shorter than 32 characters.
* **Fix:** Generate a secure 32-byte secret and set it in `.env`:
  ```bash
  python -c "import secrets; print(secrets.token_hex(32))"
  ```
  ```ini
  KIRAK_AUTH_JWT_SECRET_KEY=<generated_value>
  ```

---

### `ConfigurationError: database.name is required`

* **Root Cause:** The database name is missing in `kirak.json`. Only passwords and sensitive connection secrets are loaded from environment variables.
* **Fix:** Define the database connection block in `kirak.json`:
  ```json
  "database": {
    "type": "postgres",
    "host": "localhost",
    "port": 5432,
    "user": "myuser",
    "name": "myapp"
  }
  ```
  And set `DB_PASSWORD` in `.env`.

---

### `ConfigurationError: Invalid RLS condition`

* **Root Cause:** An `access.condition` rule in a model violates Kirak's strict regular grammar.
* **Fix:** The safe grammar permits only `field operator {variable}`, `field operator <number>`, `field = TRUE`/`FALSE`, `field = NULL`, `field IS NULL`, `field IS NOT NULL`, combined with `AND`/`OR`. Subqueries, raw functions, and string literals are prohibited. Pass string filters through `{variable}` placeholders.

---

### `asyncmy` or `asyncpg` `.pyd` blocked by Windows Application Control

* **Root Cause:** On Windows, AppLocker or WDAC blocks compiled C-extensions (`.pyd`) from executing inside untrusted directories.
* **Fix:** Recreate your virtual environment under your trusted user profile directory:
  ```powershell
  python -m venv C:\Users\<Username>\venvs\<ProjectName>
  C:\Users\<Username>\venvs\<ProjectName>\Scripts\pip.exe install .
  ```

---

### `DLL load failed while importing ...: An Application Control policy has blocked this file`

* **Root Cause:** Windows Smart App Control blocks unsigned package files it does not know yet, often those of a new release. It judges the file, not its folder, so moving the virtual environment does not help.
* **Fix:** Install an earlier release of the package. The `kirak` command names the package and prints the command, for example:
  ```powershell
  pip install "rpds-py<2026.12.2"
  ```
  Smart App Control can stay on. If it blocks `kirak.exe` itself, run the same command as `python -m kirak`, for example `python -m kirak validate models`.

---

## Authentication Errors

### `401 INVALID_TOKEN` on every request

1. **Secret Key Mismatch:** The token was minted using a different `KIRAK_AUTH_JWT_SECRET_KEY`.
2. **Algorithm Mismatch:** The token header declares an algorithm that does not match `auth.jwt_algorithm` in `kirak.json` (default `HS256`).

---

### `403 EMAIL_NOT_VERIFIED` after registration

* **Root Cause:** Kirak enforces email verification before allowing password-based login.
* **Fix:** Have the user complete the verification email link flow (open the link, then press **Verify my email**; or `POST /auth/verify-email` with the token), or mark `is_verified: true` in the database directly during development.

---

### `403 PERMISSION_DENIED` on a route that should be accessible

1. Verify the JWT `role` claim matches an entry in the model's `access` block.
2. Check if the model defines an `access` block at all -- models without an `access` block deny all operations by default.
3. Check the RLS condition: if the user's JWT lacks a claim referenced in `{variable}`, the condition evaluates to `NULL` (failing closed).

---

## Database and Migration Errors

### Concurrent requests hang on Windows SQLite

* **Root Cause:** SQLite enforces single-writer locking. On Windows, running multiple Uvicorn worker processes against one SQLite database file can cause thread lock contention that hangs requests without logging errors.
* **Fix:** Run **1 worker** on Windows when using SQLite (`uvicorn main:app --workers 1`), or switch to MySQL or PostgreSQL.

---

### `OperationalError: too many connections`

* **Root Cause:** Total pool connections across all worker processes exceeded `max_connections` on the database server.
* **Fix:** Reduce `database.pool_max` in `kirak.json`, decrease worker process counts, or place a connection pooler (PgBouncer, ProxySQL) in front of the database.

---

### `OperationalError: connection closed` / `MySQL server has gone away`

* **Root Cause:** Idle database connections were terminated by network firewalls or MySQL's `wait_timeout`.
* **Fix:** Lower `database.pool_recycle_seconds` in `kirak.json` (e.g. to `1800` or `3600`) so Kirak recycles connections before the server drops them.

---

### Migration status shows `modified`, or `kirak db migrate` stops with `migration_modified`

* **Root Cause:** The migration file on disk was edited after it was applied, altering its SHA-256 checksum. `kirak db migrate` applies nothing while an applied file differs from what the database ran.
* **Fix:**
  1. Revert edits to the migration file (for example with git), and write the change as a new migration, or
  2. If the change was intentionally applied manually, update the recorded checksum in `kirak_migrations`:
     ```sql
     UPDATE kirak_migrations SET checksum = '<new_checksum>' WHERE name = 'migration_name';
     ```

---

## Hook Errors

### Hook silently does nothing

1. Verify the hook was registered inside `on_kirak_ready(kirak)`. Hooks registered after startup do not take effect.
2. Check `logs/kirak.log` for execution errors.
3. Ensure the event name matches exactly (e.g. `after_create`, not `after_created`).

---

### `asyncio.TimeoutError` in hook logs

* **Root Cause:** An async hook's execution duration exceeded `hook_timeout_seconds` in `kirak.json` (default 5.0 seconds). A `before_*` hook that times out refuses the operation with `504 HOOK_TIMEOUT`; any other hook is logged and skipped.
* **Fix:** Move long-running tasks (API calls, email deliveries) to background tasks or scheduler jobs, or raise `hook_timeout_seconds` in `kirak.json`.

---

## Storage Errors

### `NoCredentialsError` on S3 / Wasabi / Cloud Storage

* **Root Cause:** Storage instance credentials were not set in the environment.
* **Fix:** Environment variable names use the provider instance name in uppercase:
  ```ini
  KIRAK_STORAGE_<INSTANCE>_ACCESS_KEY=...
  KIRAK_STORAGE_<INSTANCE>_SECRET_KEY=...
  ```
  For an instance named `main`, set `KIRAK_STORAGE_MAIN_ACCESS_KEY`.

---

### Uploaded file URL returns 403 or 404

* **Root Cause:** The storage instance is `private` (the default) and the file is being accessed without a signed URL.
* **Fix:** Store the returned `path` (not the signed URL, which expires). When serving files, call `kirak.storage.get_url(path, expires=3600)` to generate an active signed URL.

---

## Scheduler Errors

### `TASK_NOT_REGISTERED` (400)

* **Root Cause:** The task name passed to `enqueue()` does not match the name registered with `@kirak.scheduler.task("task_name")`.
* **Fix:** Task names are case-sensitive and must match registration strings identically.

---

### Background jobs are not processing

* **Root Cause:** The scheduler worker runs embedded within the main application process.
* **Verification Steps:**
  1. Confirm `"scheduler"` is listed in `modules` in `kirak.json`.
  2. Check startup logs for scheduler worker initialization.
  3. If using the database backend, verify pending rows in `scheduler_jobs`.
  4. If using Redis, verify `KIRAK_SCHEDULER_<INSTANCE>_URL` is set and reachable.

---

## MCP Errors

### Startup fails with "Invalid MCP server files"

* **Root Cause:** A file in `mcp/` violates schema constraints.
* **Fix:** Review the startup error log:
  * Check that `operation` points to a valid model or enabled module.
  * Ensure no duplicate tool names exist across files.
  * Verify that any tool requiring confirmation sets `"requires_confirmation": true`.

---

## Deploy Errors

Every refusal of `kirak deploy` prints its cause, what to do, and `Code: NAME`; with `--json` the problem carries
`hint` and, when one command is the way on, `next`. The full list is [Problem Codes](../reference/problem-codes.md);
these are the ones met most often.

### `NOT_LOGGED_IN` or `SESSION_EXPIRED`

* **Root Cause:** No stored login, or Studio refused it (expired or revoked). With `KIRAK_API_KEY` set, the key is
  used instead of the stored login, and it is the key that was refused.
* **Fix:** Run `kirak login`, then `kirak deploy` again. With `KIRAK_API_KEY` set, set a valid key or unset it first:
  a new login does not replace it.

### `KIRAK_VERSION_MISMATCH`

* **Root Cause:** Studio deploys exactly one Kirak version, and the installed one is different.
* **Fix:** Install the version the message names (for example `pip install kirak==X`). Coming from an older version,
  then run `kirak upgrade --apply` to move the project's files to it.

### `STUDIO_UNREACHABLE`

* **Root Cause:** Studio could not be reached (connection refused, DNS, TLS or a timeout). The deploy stops at its
  version check, before anything is built or uploaded; the live app is not affected.
* **Fix:** Check the connection (and a proxy, if one is in use), then run `kirak deploy` again.
* **If the message says the certificate could not be verified:** Check the computer's date and time. The CLI trusts
  the certificates of the `certifi` package, not the operating system's. Behind a company proxy or an antivirus that
  inspects HTTPS, set `SSL_CERT_FILE` to its certificate file (PEM).

### `DEPLOY_AHEAD` or `STUDIO_AHEAD`

* **Root Cause:** `DEPLOY_AHEAD`: a teammate deployed a newer version than this folder has. `STUDIO_AHEAD`: the app
  was changed in Studio, which pushed the change to the repository.
* **Fix:** Get the changes with the `git pull` the problem's `next` names, then deploy again. For `STUDIO_AHEAD` only,
  `kirak deploy --discard-studio-changes` overwrites Studio's changes instead. A `DEPLOY_AHEAD` whose version was
  deployed from uncommitted code cannot be pulled: ask whoever deployed it to commit and push it.

### `DRAFT_WAITING`

* **Root Cause:** The new instance needs something only you can do in Kirak Studio: buy it or upgrade the plan, choose
  where it runs, or add your cloud's credentials. The code and secrets are uploaded to a draft; nothing is live yet.
* **Fix:** Finish it at the link in the message before the time it names. Studio then deploys it and emails you; there
  is no need to run `kirak deploy` again. `kirak deploy --options` lists what each type costs.

### `PROJECT_NOT_FOUND` when logged in

* **Root Cause:** `.kirak/project.json` names a project that was deleted, or that the account in use cannot deploy
  (another account, or no developer role). Studio answers both cases alike.
* **Fix:** Log in with an account that can deploy it, or ask the project's owner for developer access. To deploy the
  folder as a new project instead, remove `.kirak/project.json`.

### `PROJECT_JSON_INVALID`

* **Root Cause:** `.kirak/project.json` is not the file Kirak Studio writes (it has no `project_id`), for example a
  file from an older Kirak CLI.
* **Fix:** Get Studio's copy from the repository it pushes to (`git pull`), or remove the file to deploy the folder
  as a new project.

### `POLL_FAILED`

* **Root Cause:** The connection to Studio was lost after the upload. The deploy may still be running in Studio.
* **Fix:** Run the `next` command, `kirak logs --deploy JOB_ID --follow`, to see how it ends. Do not deploy again
  until it has: a second deploy of other files is refused with `DEPLOY_IN_PROGRESS` while the first runs.

### `BUNDLE_TOO_LARGE`

* **Root Cause:** The compressed bundle is over Studio's upload limit. Only the files Kirak bundles count.
* **Fix:** Move or delete the large files the hint names, then deploy again.

### `MISSING_KEYS` after a successful deploy

* **Root Cause:** The app is live, but keys its configuration needs are not set in Studio, so the parts that use them
  fail.
* **Fix:** Add them in Studio, or set them in `.env` and run `kirak env push`.
