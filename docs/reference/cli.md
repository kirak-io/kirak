# CLI Reference

The `kirak` command-line interface provides tools for project scaffolding, fact inspection, static validation, schema management, database migrations, and AI coding agent development.

```bash
kirak --help
kirak --version    # prints e.g. "kirak 1.1.2"
```

---

## Machine-Readable JSON Contract

Every `kirak` command supports a `--json` flag designed specifically for automation, CI/CD pipelines, and AI coding assistants. When invoked with `--json`, the command outputs a single unformatted JSON document to `stdout` following this canonical schema:

```json
{
  "kirak_version": "1.1.2",
  "command": "validate",
  "ok": true,
  "data": {
    "valid": true,
    "errors": 0,
    "warnings": 0
  },
  "problems": [],
  "update_available": null
}
```

`update_available` is `null`, or what the CLI knows about a newer Kirak (see [Update Notice](#update-notice)): `installed`, `latest`, `security` (each release since the installed one that fixes a security issue, as `{"version", "message"}`), `supported` (`false` when the installed version is below the oldest one still supported) and `platform` (the version Kirak Studio deploys, or `null`). It comes from the CLI's cache; a command never makes a request to fill it.

### Exit Codes

| Exit Code | Name | Description |
|---|---|---|
| `0` | `SUCCESS` | Command completed successfully. The `problems` array may contain informational items or warnings, but zero errors. |
| `1` | `PROBLEMS_FOUND` | Command executed, but one or more critical errors were detected in project configuration, models, or migrations. |
| `2` | `USAGE_ERROR` | Command syntax error, invalid CLI flags, missing required arguments, or command invoked outside a Kirak project directory. |

### Redaction & Zero-Leak Guarantee

All CLI commands strictly sanitize output through `developer_redactor()`. Secret values (database passwords, API keys, JWT secrets) are **never printed to stdout or logs**, even when verbose or `--json` flags are active. The CLI reports boolean existence flags (`set: true` or `set: false`) rather than raw credential strings.

---

## Output

Without `--json`, a command writes its result to `stdout`, and progress, prompts, warnings and errors to `stderr`, so `kirak info | less` pages the result while problems stay on the terminal.

### Labels

A line that reports something starts with a label in a 7-column gutter: `error`, `warn`, `ok` or `hint`. Lines that continue it are indented under its text. An error is a block: the cause, then what to do (the problem's `hint`, and `next:` with the command to run), then its code:

```text
error  Not logged in.
       Log in with your Kirak account.
       next: kirak login --no-wait
       Code: NOT_LOGGED_IN
warn   A schema in .kirak/ was exported from another Kirak version; run `kirak schema` to update it. (7 warnings)
```

Warnings that say the same (code, message, hint and `next`) are printed once, with their count. A problem's file and path follow its message in parentheses, unless the message already names them. `--json` keeps every problem in `problems`.

### Colour and width

Each stream is coloured only when it is a terminal: `kirak info > info.txt` writes plain text while warnings on `stderr` keep their colour. Set `NO_COLOR` (any value) to turn colour off, or `FORCE_COLOR` to turn it on when the stream is not a terminal (a CI log that shows colours). There is no `--no-color` flag. On a terminal, text wraps to its width; anywhere else (a pipe, a file, a CI log, a test) lines are never wrapped. `--json` output has no colour.

### Help

`kirak --help` starts with the installed version and groups the commands in panels: **Start** (`new`, `run`, `info`, `validate`), **Database** (`db`), **Deploy** (`login`, `deploy`, `logs`, `instance-type`, `logout`), **Project config** (`env`, `modules`, `providers`, `integrations`, `mcp`, `schema`, `gen`, `fmt`, `upgrade`) and **Advanced** (`catalog`, `migration-table`, `migration-pending`, `dev`). Each command has a one-line summary there; `kirak COMMAND --help` shows its full help.

### Update Notice

The `kirak` command tells you when a newer Kirak is out, on `stderr` after the command's own output (`kirak run` says it once, before it starts serving):

```text
warn   Kirak 1.3.0 is available (installed: 1.2.4).
       Upgrade: pip install -U kirak, then run kirak upgrade --apply in each project.
```

- **What is sent.** At most once a day the CLI reads `https://kirak.io/releases.json` (the latest version, the version Kirak Studio deploys and which releases fix a security issue), or PyPI's version list when that file cannot be read. It is a plain `GET`: no query string, no install id, nothing about your project. It runs in a separate background process, so no command waits for it; the answer is cached (`%APPDATA%\kirak\version_cache.json` on Windows, `~/.config/kirak/version_cache.json` elsewhere) and shown from the next run on. Without a home folder to keep it in there is no check and no notice. Offline, the check gives up after a few seconds and tries again a day later.
- **Routine notices** (a newer release) are not shown when `KIRAK_SKIP_VERSION_CHECK` is set (any value), when `CI` or `KIRAK_NO_INPUT` is set to a true value (`1`, `true`, `yes`, `on`), or when `stderr` is not a terminal.
- **Security notices** are always shown, in all of those cases too: a release that fixes a security issue says so and names the fix. They cannot be turned off.
- **With `--json`** nothing is printed; the envelope's `update_available` carries the same facts.
- **The Kirak runtime never checks.** Only the `kirak` command does: your app's own process makes no such request, in development or in production.
- Only `X.Y.Z` releases count: a source or pre-release build of Kirak is never told to upgrade.

---

## Command Pipeline Diagram

```mermaid
flowchart TD
    CLI["kirak CLI Invocation"] --> DISPATCH{"Command Dispatcher"}

    subgraph ProjectSetup["1. Project Creation"]
        DISPATCH --> NEW["kirak new &lt;name&gt;"]
        NEW --> SCAFFOLD["Scaffold Directory &amp; JSON Schemas (.kirak/)"]
    end

    subgraph Inspection["2. Facts &amp; Discovery (Offline / Zero I/O)"]
        DISPATCH --> INFO["kirak info"]
        DISPATCH --> MODULES["kirak modules [NAME]"]
        DISPATCH --> PROVIDERS["kirak providers &lt;module&gt;"]
        DISPATCH --> CATALOG["kirak catalog"]
        DISPATCH --> ENV["kirak env"]
    end

    subgraph Verification["3. Static Validation &amp; Schema"]
        DISPATCH --> VALIDATE["kirak validate [--code]"]
        DISPATCH --> SCHEMA["kirak schema"]
        DISPATCH --> GEN["kirak gen types [--out FILE] [--check]"]
        DISPATCH --> FMT["kirak fmt [--check]"]
        VALIDATE --> PROBLEMS{"Has Problems?"}
        PROBLEMS -->|Errors| EXIT1["Exit Code 1"]
        PROBLEMS -->|Clean| EXIT0["Exit Code 0"]
    end

    subgraph DatabaseOps["4. Database Lifecycle"]
        DISPATCH --> DB_DIFF["kirak db makemigrations [--allow-data-loss | --review] [--dry-run | --check | --empty | --merge]"]
        DISPATCH --> DB_MIGRATE["kirak db migrate"]
        DISPATCH --> DB_STATUS["kirak db status"]
    end

    subgraph AgentDev["5. AI Agent &amp; MCP Tooling"]
        DISPATCH --> DEV_MCP["kirak dev mcp (stdio)"]
        DISPATCH --> MCP_INSPECT["kirak mcp inspect &lt;name&gt;"]
        DISPATCH --> MCP_OAUTH["kirak mcp oauth-client add &lt;name&gt;"]
    end

    subgraph CloudOps["6. Cloud Deployment"]
        DISPATCH --> DEPLOY["kirak deploy [--instance] [--type] [--options]"]
        DISPATCH --> LOGS["kirak logs [--deploy] [--follow] [--app]"]
        DISPATCH --> INSTANCE_TYPE["kirak instance-type [essential|elastic]"]
        DISPATCH --> ENV_PUSH["kirak env push"]
        DISPATCH --> AUTH_CLI["kirak login / logout"]
    end
```

---

## Core Commands

### `kirak new`

Scaffolds a new Kirak application directory with pre-configured schemas, models, hooks, and agent instructions.

```bash
# Standard scaffolding (defaults to MySQL)
kirak new my-api

# PostgreSQL project
kirak new my-api --database postgres

# SQLite project (zero-server local setup)
kirak new my-api --database sqlite

# Scaffold in current directory (preserves existing files)
kirak new my-api --here
```

#### Options

| Option | Flag | Description |
|---|---|---|
| `--database` | `-` | Target database engine: `sqlite` (default), `postgres`, or `mysql`. Sets `kirak.json` database block and sets appropriate driver dependencies in `pyproject.toml`. On every database engine, `.gitignore` automatically lists `/var/` (the isolated SQLite metrics store) and `/logs/` (`kirak.log`): runtime output that holds request data, not application code. |
| `--dir` | `-d` | Parent directory for the new project (defaults to current directory). |
| `--here` | `-` | Scaffolds into the current directory instead of creating a subdirectory. Fails if `kirak.json` already exists. |

It prints the files it created, then an `ok` line and the next commands to run:

```text
ok     Created project my-api in /home/me/my-api
       Next steps:
         cd my-api
         pip install .            # Kirak with the sqlite driver, uvicorn, python-dotenv
         kirak db makemigrations  # writes the first migration
         kirak db migrate         # applies it to the database
         kirak run                # serves the API at http://127.0.0.1:8000, restarting on changes
```

A refused name or an existing directory is an `error` block on `stderr` (exit code 2 for a usage error, 1 when the directory or `kirak.json` already exists).

#### Generated Structure

```
my-api/
+-- main.py              # Application entry point with create_kirak_app()
+-- kirak.json           # Manifest configuration
+-- .env.example         # Required environment variables (secrets only)
+-- .gitignore           # Ignores DB files, /var/ (metrics store), /logs/ (kirak.log)
+-- .gitattributes       # Names the merge driver of migrations/models_snapshot.json
+-- pyproject.toml       # Project metadata and dependencies
+-- AGENTS.md            # Guidelines and instructions for AI coding assistants
+-- KIRAK.md             # Project doc for AI coding agents
+-- CLAUDE.md            # Imports AGENTS.md and KIRAK.md for Claude Code
+-- GEMINI.md            # Imports AGENTS.md and KIRAK.md for Gemini CLI
+-- .kirak/              # Exported JSON Schemas for editor autocomplete
+-- models/
|   +-- posts.json       # Sample model with row-level access control
+-- src/                 # The project's Python: hooks, agent tools, routes, tasks, providers
|   +-- __init__.py      # register(kirak), passed to create_kirak_app(on_kirak_ready=...) in main.py
|   +-- hooks.py         # Sample lifecycle hook stubs
+-- migrations/          # SQL migrations managed by Kirak
```

`src/` is the default place for Python, not a requirement: Kirak runs what `on_kirak_ready` registers, wherever the code is. See [Where the Code Lives](../concepts/hooks.md#where-the-code-lives).

---

### `kirak info`

Inspects and reports project facts by reading local files without importing project code or connecting to a database.

```bash
kirak info
kirak info --json
kirak info --dir ../other-project
```

#### Reported Information (`data` object)
- `kirak_version`: Installed version of Kirak runtime.
- `project_root`: Absolute path to project root.
- `manifest`: Current `kirak.json` configuration merged with `kirak.local.json`.
- `modules`: List of enabled modules.
- `models`: Model layout (`directory` vs `file`), path, and model names.
- `agents`: List of declared agent names (`agents/*.json`).
- `mcp_servers`: Declared MCP servers and their exposed tools (`mcp/*.json`).
- `migrations`: Pending migrations and snapshot state.

As text it is a key/value block (`none` dimmed on a terminal); warnings with one code print once, with their count:

```text
Kirak 1.1.2
Project:    /home/me/my-api
Manifest:   kirak.json
Modules:    payments
Models:     2 models in models/: posts, tags
Agents:     none
MCP:        none
Migrations: 1 file, no snapshot
Schemas:    exported to .kirak/
```

---

### `kirak validate`

Performs multi-layered static verification across models, manifest settings, agents, MCP tools, and Python code.

```bash
# Validate entire project
kirak validate

# Validate specific subsystem
kirak validate models
kirak validate manifest
kirak validate agents
kirak validate mcp
kirak validate integrations

# Validate several subsystems in one run
kirak validate manifest,integrations

# Test a draft file before writing it to disk
kirak validate models --file ./draft_model.json

# Test a single file replacement
kirak validate --override model:posts=./draft_posts.json

# Static code analysis (validates hook events, imports, and route conflicts)
kirak validate --code

# Strict mode: models without an access block are errors
kirak validate --strict --json
```

#### Verification Layers
1. **Schema Compliance**: Validates every JSON file against `.kirak/*.schema.json`. A project with no models is valid: a `models/` folder that is missing or empty starts with only the built-in tables.
2. **Referential Integrity**: Verifies foreign keys, relation references, and hook names.
   **Access Rules**: Reports an operation with two rules for one role (`duplicate_access_rule`), and checks tenant models: the tenant column, one tenant id type across the app, `unique: true` fields on tenant models (a warning, an error with `--strict` or `strict_access`), and the tenant table's rules. See [Defining Models](../concepts/models.md#6-tenant).
3. **Secret Leak Detection**: Rejects credentials, private keys, or passwords written inside `kirak.json` or model files.
4. **Python Code Inspection (`--code`)**: Uses AST parsing to check that hooks subscribe to valid events without executing arbitrary code.
5. **Migrations**: Warns with `models_not_migrated` when a model change has no migration yet, as `kirak db makemigrations --check` finds it, with the command to run in its hint: `kirak deploy` refuses such a project. Migration files without their `models_snapshot.json` are a `no_snapshot` warning. When the check cannot run (a merge conflict in `models_snapshot.json`), the warning is `migrations_not_checked`, with the cause. The exit code and `data.valid` stay as they are. The check reads no database. It is skipped when the models or `kirak.json` have errors, for a draft (`--file`, `--override`), and when the kinds named leave out `models`.

As text, `stdout` gets a summary line (`ok     No problems found.`, `ok     Valid, with 2 warnings.` or `error  1 error, 2 warnings.`) and `stderr` the problems: those of no file first, then one heading per file with that file's problems under it (each shows only its path inside the file; warnings with one code are merged within the file). `--json` keeps the validators' order.

```text
kirak.json
error  Additional properties are not allowed ('bogus' was unexpected)
       Code: schema_additional_properties

models/posts.json
error  Invalid models.json: 'bogus' is not one of [...] (posts.schema.title.type)
       Code: schema_enum
```

---

### `kirak modules` & `kirak providers`

Explores the Kirak catalog of modules and pluggable backends.

```bash
# List all built-in modules
kirak modules

# Inspect a specific module in detail
kirak modules payments
kirak modules payments --json

# List providers for a module
kirak providers storage

# Inspect a specific provider's configuration schema
kirak providers storage aws
kirak providers storage aws --json
```

The lists are tables; on a terminal the summary column wraps to its width, anywhere else each row stays on one line.

---

### `kirak catalog`

Dumps the complete Kirak runtime catalog as a single comprehensive document. Includes all modules, providers, parameter specifications, hook events, and social backends.

```bash
kirak catalog --json > catalog.json
```

Without `--json` it prints the counts of modules and providers and a `hint` line pointing to `--json`.

---

### `kirak env`

Scans `kirak.json` and reports every environment variable required by enabled modules and configured providers.

```bash
kirak env
kirak env --json
```

The text output is a table of every variable, whether it is set and required, and what needs it (`(or ALT)` after a variable that accepts another name; under an integration's secret, where to get it). On a terminal a set variable's `yes` is green, an optional one's `no` dim and a missing required one's `no` red. A summary line follows, naming the missing required variables (exit code 1). With `--json`, each of them is an `env_missing` error in `problems`:

```text
VARIABLE                       SET  REQUIRED  NEEDED BY
DB_PASSWORD                    no   no        core
KIRAK_AUTH_JWT_SECRET_KEY      yes  yes       auth
KIRAK_AUTH_VERIFICATION_KEY    no   yes       auth

error  1 required variable is not set: KIRAK_AUTH_VERIFICATION_KEY
       Set them in the project's .env or the environment; `kirak env push` sends them to Studio.
```

With every required variable set, the summary is `ok     Every required variable is set.`

#### `kirak env push`

Pushes the project's secrets from `.env` to one of the project's instances in Studio, allowing the deployed application to read updated secrets without re-deploying code.

```bash
# Push secrets from .env in project root to the project's only instance
kirak env push

# A project with several instances: name one (by name or id, as .kirak/project.json lists them)
kirak env push --instance staging

# Push from a custom env file
kirak env push --file prod.env

# Dry run: view what variables would be pushed (values masked as ***)
kirak env push --dry-run
kirak env push --json
```

- **Targeted Transmission:** Transmits only the secrets the project configuration actually reads: core and module secrets (`DB_PASSWORD`, `KIRAK_REDIS_URL`, `KIRAK_AUTH_*` keys), AI model API keys (`OPENAI_API_KEY`, etc.), per-instance provider secrets from `kirak.json` (`KIRAK_PAYMENT_<INSTANCE>_SECRET_KEY`, etc.), and active social login secrets (`SOCIAL_AUTH_<NAME>_SECRET`).
- **Which Instance:** The secrets go to the instance `--instance` names, or the project's only instance, as `.kirak/project.json` lists them; they are that instance's own and reach no other. With several instances and no `--instance` nothing is sent (`INSTANCE_REQUIRED`). An unclaimed preview, which has no `.kirak/project.json`, pushes to its project.
- **Skipped Variables:** Every unread variable, and any variable with an empty value, is skipped and reported under `skipped`.
- **Existing Secrets:** A secret the project already has in Studio keeps its value there (change it in Studio), except on a waiting draft, where a push replaces the value an earlier push saved. A kept secret is listed on one line, `Secrets already set in Studio, kept as they are there (change them in Studio)` (`kept` in `--json`). A value Studio refuses, empty or over its size limit, is listed with the reason, `Secrets Studio did not save: BIG_KEY (over its 64 KB limit).` (`refused` in `--json`, each `{name, reason, limit_bytes}`); pushing it again cannot help.
- **Zero-Leak Output:** The output names the variables only (`pushed_variables`, `kept`, `refused`, `skipped`), never printing raw secret values.
- **Authentication:** Requires an active login (`kirak login` or `KIRAK_API_KEY`) or an active deployment claim token. Without them, reports `NOT_LOGGED_IN`, or `NO_PROJECT` when the folder has not deployed yet (exit code 1). A preview claimed into an account refuses its claim token with `NOT_LOGGED_IN`, worded as `kirak deploy` words it: "This preview has been claimed into an account." with the hint to log in with the account that claimed it. A refused login is `SESSION_EXPIRED`, an unreachable Studio `STUDIO_UNREACHABLE`, and any other refusal Studio's own code with its message.

---

### `kirak schema`

Exports JSON Schemas corresponding to the currently installed Kirak version into `.kirak/`.

```bash
# Export all schemas to .kirak/
kirak schema

# Print a specific schema to stdout
kirak schema --print model
kirak schema --print manifest
```

Writing ends with one `ok` line naming the count and the folder. `--print` writes the schema alone, as raw JSON, to `stdout`; an unknown name is an `error` on `stderr` with exit code 2.

---

### `kirak gen types`

Writes TypeScript types for a client of the app's API: each model's records, filters and CRUD operations, the enabled modules' routes and your custom routes, read from the project's files. It connects to no database, runs none of the project's own Python and starts no app.

```bash
# Write the file (its folder is created when missing)
kirak gen types --out ../web/src/kirak.gen.d.ts

# In CI: exit 1 when the file no longer matches the project
kirak gen types --out ../web/src/kirak.gen.d.ts --check

# Print the types
kirak gen types
```

| Option | Flag | Description |
|---|---|---|
| `--lang` | `-` | Language to write: `ts` (default). |
| `--out` | `-o` | File to write, relative to the current directory. Default: `sdk.types` in `kirak.json`; with neither, the types go to `stdout`. |
| `--check` | `-` | Write nothing. Exits `1` with `types_stale` when the file is missing or does not match; line endings do not count. |
| `--register` / `--no-register` | `-` | Whether the file sets the types of every client of the `kirak` npm package in the app. Default: `sdk.register` in `kirak.json` for its file, else it does. |
| `--dir` | `-d` | Project directory, or any directory inside it. |
| `--json` | `-` | The envelope; `data` has `language`, `file`, `up_to_date`, `written` and, when no file is named, `content`. |

**Kept up to date.** Name the file in `kirak.json`, relative to the project folder:

```json
{
  "sdk": { "types": "../web/src/kirak.gen.d.ts" }
}
```

`kirak gen types` then writes it without `--out`, `--check` compares it, and `kirak run` refreshes it as it starts and whenever a model, `kirak.json`, an agent, an MCP server or a Python file changes. A project that cannot be read leaves the last good file in place, with a warning. A file there that `kirak gen types` did not write is never replaced.

The file holds types only, so it adds nothing to a bundle. Do not edit it: change the project and run the command again. A file that is already right is left untouched, and the same project always gives the same file. It has names, types and `enum` values (a provider parameter lists the instance names in `kirak.json`), never a default, a credential or a secret. It names every model that is not `internal`, with the fields some role can read or write, so treat it as you treat `openapi.json`.

With the [`kirak` npm package](https://www.npmjs.com/package/kirak) (0.5.0 or later), `createClient()` has these types as soon as the file is part of the TypeScript project. An app that calls two backends registers one file, writes the other with `--no-register` and names its schema: `createClient<KirakSchema>(url)`. The file compiles without the package too.

```ts
import type { KirakModels, KirakOperations } from "./kirak.gen";

type Post = KirakModels["posts"]["Row"];
type NewPost = KirakModels["posts"]["Insert"];
type FetchPosts = KirakOperations["posts.fetch"];
```

- **`KirakModels`:** by model name, `Row` (a record as returned), `Insert`, `Update` and `Filters` (`<field>` and `<field>__<operator>`).
- **`KirakOperations`:** by the URL path with `.` for `/`, without the CRUD `prefix`: `"posts.fetch"` (a model's slug and the operation), `"auth.login"`. Each has its HTTP `method` and its `calls`; one entry per method, as a union, when a path has several. A call has the `query` string and the JSON `body` you send, each only when the route takes one, and the `data` of the answer. An operation whose answer depends on what you send has two calls: the first one that fits is the right one. The first call of `fetch` and `search` has `select`, that of `count` has `group_by`; the second call of `create` and `update` is the bulk one.
- **`KirakPathOperations`:** the same for a path with a parameter, such as `"auth.mfa.methods.{method_id}"`, with its `name` as a pattern: `` `auth.mfa.methods.${string}` ``.
- **`KirakSchema`:** all of these, the `errorCode` values of Kirak and the enabled modules, and `format`, a number that changes when the shape of the file does.

| Field | In the types |
|---|---|
| Not `required` | Can be `null` |
| `access.fields` limits who reads it | Optional in `Row`: other roles' records do not have it |
| `"read": []` | Not in `Row` or `Filters` |
| `"write": []`, and the fields Kirak sets (`id`, `created_at`, `updated_at`, `deleted_at`) | Not in `Insert` or `Update` |
| Has a default, is filled from the caller, or only some roles write it | Optional in `Insert` |
| `decimal` | `number`, as the API answers it |
| `timestamp`, `datetime`, `date` | `string` (ISO 8601) |
| `json` | `unknown` |

A required field that a `before_create` hook sets is still required in `Insert`: hooks are not read.

| Route | In the types |
|---|---|
| A module's route | Typed as `openapi.json` describes it |
| `/integrations/{name}/proxy` | Takes any `query` and `body`: the provider decides |
| A custom route | Named with its method; `query` and `body` take anything, `data` is `unknown` |
| File uploads, HTML pages, redirects, webhooks, and the routes of operators (admin, scheduler, monitoring) | Left out |
| GraphQL and MCP | Left out |
| A custom route with `include_in_schema=False` on it or on its `APIRouter` | Left out |
| A path with a `.` in it or a trailing `/` | Left out: the name could not say it |

Custom routes are found by reading the Python files, never by running them, so a route whose path is only known at run time is not there.

A project whose app would not start (an invalid `kirak.json` or model) is a `command_failed` problem naming the cause; the existing file is left as it is.

---

### `kirak run`

Serves the project with uvicorn, in place of typing the uvicorn command. It finds the project root from the current directory (or `--dir`), runs from there, and needs `uvicorn` installed (`pip install "uvicorn[standard]"`; a project from `kirak new` already depends on it).

```bash
# Local development: http://127.0.0.1:8000, restarting when a project file changes
kirak run

# Another app module, host or port
kirak run --app main_auth:app --host 0.0.0.0 --port 8001

# Apply the pending migration files, then serve
kirak run --migrate

# Several worker processes (turns reload off)
kirak run --no-reload --workers 4
```

| Option | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Address to listen on; `0.0.0.0` accepts connections from other machines |
| `--port`, `-p` | `$PORT`, else `8000` | Port to listen on |
| `--reload` / `--no-reload` | on | Restart when a project file changes. Changes under `logs/`, `var/`, `.kirak/`, `.venv/` and `migrations/` are ignored. Off with `--workers` |
| `--workers`, `-w` | 1 | Number of worker processes |
| `--app` | `main:app` | The ASGI app as `module:attribute` |
| `--migrate` | off | Apply the pending migration files first, as `kirak db migrate` does. If one fails, the app is not started (exit 1) |

**Migrations.** Before serving, it warns on `stderr` when a model change has no migration (run `kirak db makemigrations`) and when the database has not applied every file in `migrations/` (run `kirak db migrate`), and then starts anyway. It only reads the database, so starting the app never changes a shared one; a database that cannot be read within 5 seconds is a warning too. `--migrate` applies the files; it never writes a migration.

**Client types.** With `sdk.types` in `kirak.json`, it keeps that file up to date while it serves (see [`kirak gen types`](#kirak-gen-types)). Only with reload on, and only when the file's folder exists. Restart it after adding the key. The running app itself restarts for a Python file only: restart it to serve a changed model.

Before uvicorn starts it prints a dimmed line on `stderr` with the URL and, unless `kirak.json` turns `docs` off, the docs page (`Serving http://127.0.0.1:8000  (docs: http://127.0.0.1:8000/docs)`). It exits with code 2, with an `error` block, outside a project, when the `--app` module file is missing, when `$PORT` is not a number, or when uvicorn is not installed. For production process managers and worker counts, see [Performance](../guides/performance.md).

---

### `kirak fmt`

Canonically formats `kirak.json`, `models/*.json` (or `models.json`), `agents/*.json`, and `mcp/*.json` with standard 2-space indentation and consistent key ordering.

```bash
# Format all project JSON declarations in place
kirak fmt

# Check formatting without modifying files (exits 1 if unformatted files exist)
kirak fmt --check

# Format a specific project directory
kirak fmt --dir ./my-project
```

- **In-Place Formatting:** Formats and writes updated files back to disk, printing each modified file path, then an `ok` line with the count (`ok     Formatted 2 files.`).
- **CI Enforcement (`--check`):** In CI/CD pipelines or pre-commit hooks, `--check` prints an `error` block on stderr listing the unformatted files and exits with code `1` (or an `ok` line and exit code `0` if all files conform).
- **JSON Syntax Errors:** If any target file contains invalid JSON syntax, prints the parse error as an `error` line and exits with code `1`.

---

### `kirak upgrade`

Moves a project's files to the installed Kirak version. `kirak.json` `kirak_version` names the Kirak version the files are written for (`kirak new` sets it). A release that renames or removes something a project writes ships upgrade steps; `kirak upgrade` runs the steps of every release after the project's `kirak_version` up to the installed one, oldest first, so a project can skip releases.

```bash
# What upgrading changes; writes nothing
kirak upgrade check

# The changes as diffs (dry run)
kirak upgrade

# Write them and set kirak_version to the installed Kirak
kirak upgrade --apply
```

Upgrading a project:

```bash
pip install -U kirak
kirak upgrade check
kirak upgrade --apply
kirak validate
kirak db makemigrations   # when Kirak's own tables changed
```

- **What a step changes:** JSON only: `kirak.json`, `kirak.local.json`, the model files, `agents/*.json` and `mcp/*.json`. A changed file is written in `kirak fmt` format. Python files (hooks, custom routes) are never rewritten: a step reports what to change in them as an `upgrade_needs_human` warning with the file.
- **`kirak upgrade check` reports:** `kirak_version` against the installed Kirak (`status`: `current`, `behind`, `ahead` or `unknown`), the steps that would run, each file change as a unified diff, the `kirak validate` problems left once the changes are made, Kirak's own tables that `migrations/models_snapshot.json` does not have yet or has in another shape (`builtin_tables`: `added`, `changed`; `null` without a snapshot), and schemas in `.kirak/` exported from another version (`schemas_stale`).
- **`kirak upgrade --json`:** `data` has `project_kirak_version`, `installed_kirak_version`, `status`, `steps` (`id`, `version`, `summary`), `changes` (`file`, `diff`) and `written` (the files written; empty on a dry run).
- **Refusals:** a project written for a newer Kirak than the installed one exits `1` with `kirak_version_ahead`; an invalid `kirak_version` with `kirak_version_invalid`; a project JSON file that is not valid JSON with `upgrade_file_unreadable`. Nothing is written in any of these cases.
- **No `kirak_version`:** a warning (`kirak_version_missing`); every step up to the installed Kirak is checked, and `--apply` adds the key.
- Reads the project's files only: no database access, no project code imported. The dev MCP server has the same check as `kirak_upgrade_check`.

---

### `kirak migration-pending`

The migration files a deploy target's database has not applied yet, as JSON. The target sends the versions its database has applied and their checksums; the command reads the project's folder and no database, so the files are judged by the Kirak the app runs, by the same rules as `kirak db migrate`.

```bash
echo '{"dialect": "postgresql", "applied": {"20261201120000": "3f9a0c1e7b2d4a6f"}}' \
  | kirak migration-pending --project ./my-app --json
```

- **Request:** `dialect` (`mysql`, `postgresql` or `sqlite`) and `applied`, an object of version to checksum for every file the database has applied (the `version` and `checksum` columns of `kirak_migrations`; `{}` for a new database). A checksum is the first 16 hex characters of the file's SHA-256, as `kirak db migrate` records it.
- **`--project`:** the project's root folder itself, with `kirak.json` (default: the current folder). A folder without it exits `2` with `not_a_project`.
- **`data.pending`:** the files to apply, in version order: `version`, `name`, `checksum` (record it with the file), `statements` (the file's block for the dialect, split as the database reads it) and `drops` (the tables and columns its header names, `"column posts.status"`, `"table old_table"`, for the target to confirm). `data.out_of_order` names the pending files older than the newest applied one: they are applied in version order, with a warning.
- **Refusals (exit `1`):** apply nothing when any problem is reported. `models_not_migrated` (a model change has no migration, as `kirak db makemigrations --check`), `no_snapshot`, `migration_modified` (an applied file changed), `migrations_behind` (the database applied a version the folder lacks: deploy from a folder that has it), `migration_needs_review` (a pending file still has its `-- kirak: needs review` line), `migration_statement_refused` (transaction control or a psql command) and `migration_unreadable` (no block for the dialect, or a quote left open). Each file problem names the file in `file`.
- **`baseline` (deploying an older version):** the `models_snapshot.json` of the version whose migration files are exactly those the database applied. It is used only when the database applied a version the folder lacks: instead of `migrations_behind` (and of `models_not_migrated`), the folder's models are compared with the baseline. They fit when the newer schema still has every table and column they use, with the same settings, and adds no required column without a default to their tables; anything else is `older_version_unfit`, one problem per model or field. A change only hand-written SQL made is not seen.

---

### `kirak migration-table`

The `CREATE TABLE IF NOT EXISTS kirak_migrations` statement for a dialect (`mysql`, `postgresql`, `sqlite`), as JSON in `data.sql`. A deploy target runs it before it reads the applied versions or applies the files `kirak migration-pending` returns. It reads and writes no database.

```bash
kirak migration-table --dialect postgresql --json
```

The table has one row per applied file: `id`, `version`, `name`, `checksum` and `applied_at`.

---

## Database Migration Commands (`kirak db`)

All `kirak db` commands execute from the project root and manage the database schema declaratively.

A database error is an error block: the driver's message, then what to do (for a database that does not exist, a server that refuses the connection or the login, or a SQLite file that cannot be opened, the hint names the server or file from `kirak.json`), then its code, the one `kirak db status --json` reports for it: `db_unreachable` for a server that refuses the connection, `db_auth_failed` for a refused login, `command_failed` for any other database error:

```text
error  [Errno 111] Connect call failed ('127.0.0.1', 5432)
       Could not reach the database server at 127.0.0.1:5432: check that it is running and that database.host and database.port in kirak.json are right.
       Code: db_unreachable
```

`kirak db migrate` writes plain text when its output is not a terminal (no colour codes), so a tool can read its last lines.

```mermaid
sequenceDiagram
    autonumber
    actor Dev as Developer / Agent
    participant CLI as kirak db
    participant Snap as models_snapshot.json
    participant Mig as migrations/
    participant DB as Target Database

    Dev->>CLI: kirak db makemigrations "add_rating"
    CLI->>Snap: Compare models/*.json vs. Snapshot
    CLI->>CLI: Generate non-destructive SQL DDL
    CLI->>Mig: Write 0002_add_rating.sql
    CLI->>Dev: Migration created

    Dev->>CLI: kirak db migrate
    CLI->>DB: Query applied migration log table
    CLI->>DB: Execute pending SQL statements inside transaction
    CLI->>Snap: Update models_snapshot.json
    CLI->>Dev: All migrations applied successfully
```

### `kirak db makemigrations`

Compares the current `models/` definitions against `migrations/models_snapshot.json` and generates a new SQL migration file.

**The first migration needs no database.** With no snapshot and no migration file yet (a new project), it writes the first migration, creating every table (yours and Kirak's own), named `initial` unless you give a name, and the snapshot. Nothing connects to a database, so it works in CI or before a database exists; `kirak db migrate` then applies it. `migrations/` holding migration files but no snapshot is refused with `no_snapshot`: restore the snapshot, for example with git, since without it the next migration would create every table again.

```bash
# Generate migration file
kirak db makemigrations add_user_avatar

# Write the drops of removed tables and columns
kirak db makemigrations remove_legacy --allow-data-loss

# Draft what strict mode refuses as commented SQL to finish by hand
kirak db makemigrations retype_price --review

# Dry run: view generated SQL without writing migration files
kirak db makemigrations --dry-run
kirak db makemigrations --dry-run --json

# Exit 1 when a model change has no migration yet (CI, before a deploy)
kirak db makemigrations --check
kirak db makemigrations --check --json

# An empty migration for SQL you write yourself
kirak db makemigrations backfill_slugs --empty

# Resolve a git conflict in migrations/models_snapshot.json
kirak db makemigrations --merge
```

**Strict by default.** The file holds only SQL that runs exactly as written, on MySQL, PostgreSQL and SQLite alike, so what you review is what every database runs:

- **Refused changes (`unsafe_change`).** A change a migration cannot apply safely to the rows already in a table stops the command, naming the model and field: a changed `type`, `required`, `default`, `unique`, `max_length`, `precision` or `scale` on an existing field; a new required field without a `default`; a unique index added or removed; a changed `table`, `soft_delete`, `timestamps` or `id_type`. One file runs on every dialect, so a change any of them refuses is refused (SQLite could rebuild the table for a type change, MySQL and PostgreSQL cannot change it safely). Change the model, or pass `--review`.
- **Drops (`drops_need_confirmation`).** A removed table or field deletes its data when the migration runs, so the drop is written only with `--allow-data-loss`. Without it the command stops and names each drop. To rename a field and keep its data, set `renamed_from` ([Renaming a Field](../concepts/models.md#renaming-a-field)).
- **SQLite drops a column by rebuilding the table** (its `DROP COLUMN` fails on an indexed or unique column): the SQLITE block creates the new table, copies the rows, drops the old table and renames the new one, and the header notes `~ TABLE REBUILT (SQLite)`.
- **Order.** Schema changes run first, then Kirak's data steps (`-- + DATA STEP:`), then the drops and SQLite rebuilds, so a data step can write a new column and still read one that is about to go.

**Every drop is named in the file's header**, one line each, whatever the mode: `-- + DROP: posts.status` for a column, `-- + DROP: old_table` for a table. A deploy reads these lines to confirm the drops with you. A drop you write by hand into a migration has no such line unless you add it, and is then not confirmed.

**`--review`** writes what strict mode refuses, and the drops, as commented SQL, and adds the header line `-- kirak: needs review` when the file has any. The command exits `0` but says the file must be finished: edit the SQL, then delete the `-- kirak: needs review` line. Deleting the line without applying the commented SQL leaves the database behind the snapshot. `--review` and `--allow-data-loss` together are a usage error (exit `2`).

**`--dry-run`** shows the SQL strict mode would write, drops included without `--allow-data-loss`, and with `--review` the review draft. Its `--json` `data` has `changes`, one list of statements per dialect (`mysql`, `postgresql`, `sqlite`), `notes`, and `drops` (`"table old_table"`, `"column posts.status"`).

**`--check`** writes nothing and reads no database. It exits `0` when every model change has a migration, and `1` with `models_not_migrated` when not, listing what `kirak db makemigrations` would write, drop and refuse; its hint says which command to run next. Use it in CI, like Django's `makemigrations --check`. Its `--json` `data` has `migrated` (true or false), `notes` (each change, as in a migration's header), `drops` (as in `--dry-run`) and `refused` (each change strict mode refuses, naming the model and field and what to do). A new project with no migration yet is not migrated.

**`--empty`** writes a migration with an empty block per dialect for SQL you write yourself: a data fix, an extra index, a constraint the models cannot express. It needs a name, changes no model and leaves the snapshot as it is, so it is not the way to finish a refused model change: the next `makemigrations` would refuse the change again. Use `--review` for that. Name each table or column your SQL drops on a header line (`-- + DROP: table` or `-- + DROP: table.column`), so a deploy asks before deleting the data. The SQL may hold anything the database runs one statement at a time: a `;` inside a string, a quoted name, a comment, a PostgreSQL dollar quote (`DO $$ ... $$`, a function body) or the `BEGIN ... END` body of a trigger, procedure, function or event does not end the statement. A string, quoted name, comment or dollar quote left open makes `kirak db migrate` stop before running anything from that file.

`--dry-run`, `--check` and `--empty` cannot be combined, and `--review` and `--allow-data-loss` do not apply to `--check` or `--empty` (exit `2`). `--merge` combines with none of them.

#### Merging the snapshot

Two branches that each add a migration both rewrite `migrations/models_snapshot.json`, and git conflicts when their edits are next to each other. `--merge` merges the file as data:

```bash
# During a conflict: reads git's base, ours and theirs, writes migrations/models_snapshot.json
kirak db makemigrations --merge
git add migrations/models_snapshot.json

# Or from three files: writes the result over OURS
kirak db makemigrations --merge BASE OURS THEIRS
```

Each field, each index (matched by its columns) and each other key of a model is merged on its own. A change on one side is taken, and the same change on both sides is taken once. What both sides changed differently, or one side changed and the other removed, is refused with one `snapshot_conflict` per field, index or key, naming it and what each side has; nothing is written and the exit code is `1`. Then stop the merge (`git merge --abort`), change the model on one branch to the definition to keep, run `kirak db makemigrations` there, commit, and merge again.

It reads neither the models nor a database: each side's snapshot records what that side's migration files did, so the result records what both sides' files do. Run `kirak db makemigrations --check` after the merge to see model changes that still have no migration. When both branches made the same change, both migration files hold its SQL: remove it from the file that is not applied anywhere yet, or the second one fails (a column added twice).

While the file still has conflict markers, `kirak db makemigrations` (also `--check` and `--dry-run`) and `kirak deploy` stop with `snapshot_unmerged`, whose `next` is this command.

No conflict in progress, or no git, is a `command_failed` problem (exit `1`); a file that cannot be read is `bad_argument` (exit `2`). `--json` gives `data.written`, the file written, and `data.from_git` (false with three files).

**As a git merge driver**, it runs by itself in every merge. `kirak new` writes the line that names the driver in `.gitattributes`; in an older project, add it:

```text
migrations/models_snapshot.json merge=kirak-snapshot
```

Git takes no commands from a repository, so register the driver once in each clone, with `kirak` on the `PATH` git runs with:

```bash
git config merge.kirak-snapshot.driver "kirak db makemigrations --merge %O %A %B"
```

Without it, git merges the file as text. When the driver refuses, git leaves your side's file in place, without conflict markers, and marks it as conflicted. GitHub's web merge runs no custom driver: resolve such a pull request locally.

It refuses (`unsafe_change`) two changes to Kirak's own tables (the core, module and auth tables) even with `--review`: a new required field without a default, and a change to a column whose type Kirak takes from your models (`auth_tenant_members.tenant_id`, from your tenant columns): a new type or a shorter `max_length`, even on an empty table. Keep your old column type, or in development run `kirak db reset --force`, delete `migrations/` and run `kirak db makemigrations` and `kirak db migrate`.

Each refusal (`unsafe_change`, `drops_need_confirmation`, and `no_snapshot` when migration files have lost their snapshot) prints as an error block, the cause first and the fix on the lines under it:

```text
error  posts: id_type changed from 'integer' to 'uuid7'; a table's id cannot change between integer and UUID.
       To keep the table, set "id_type": "integer" in the model (Kirak's own tables cannot be kept).
       Or, in development, run `kirak db reset --force`, delete migrations/ and run `kirak db makemigrations` and `kirak db migrate`.
       Code: unsafe_change
```

With `--dry-run` the same refusals are the `problems` of the `--json` envelope, each message whole.

---

### `kirak db migrate`

Applies all pending migrations to the configured database.

```bash
kirak db migrate
```

- Acquires a migration lock to prevent concurrent deployment conflicts.
- Executes migrations sequentially. On PostgreSQL and SQLite each file and its
  `kirak_migrations` row run in one transaction, so a file that fails leaves nothing applied.
  MySQL commits each DDL statement on its own: a failed file keeps the statements before the
  failure and is not recorded, so fix the file and the database by hand before running again.
- Records applied migrations in the internal `kirak_migrations` table.
- Checks every file before running any, and refuses with nothing applied when:
  - an applied file was edited (`migration_modified`): the database has what the file used to say. Put the file back as it was applied (for example with git) and write the change as a new migration;
  - a pending file holds a transaction-control statement (`BEGIN`, `COMMIT`, `ROLLBACK`, `SAVEPOINT`, `RELEASE`, `START TRANSACTION`, `END`, `ABORT`) or a psql command (a line starting with a backslash) (`migration_statement_refused`). Kirak runs each file in a transaction it owns, and a deploy to a server sends the SQL through psql. The `BEGIN ... END` body of a trigger or function is not transaction control;
  - a pending file cannot be read: no block for the database, or a string, quoted name, comment or dollar quote left open.

  Each refusal is an error block naming the file, with what to do and its code.
- Warns (`migration_file_missing`) about each applied migration whose file is not in `migrations/`: put it back, for example with git. The pending files are applied.

---

### `kirak db status`

Shows the execution status of all migrations (applied, pending, modified, or applied with no file).

```bash
kirak db status
kirak db status --json
kirak db status --deployed
kirak db status --deployed --json
kirak db status --deployed --instance staging
```

```text
VERSION         NAME                    STATUS   APPLIED AT
20260801100000  20260801100000_initial  applied  2026-08-01 10:00:05
20260802090000  20260802090000_tags     pending
```

A migration edited after it was applied shows `applied (MODIFIED)`; `kirak db migrate` refuses to run until it is put back (`migration_modified`). A migration the database has applied but `migrations/` has no file for shows `applied (FILE MISSING)`, a `migration_file_missing` warning in `--json`.

A pending migration older than the newest applied one, usually from a branch merged late, shows `pending (OUT OF ORDER)`; with `--json` its `status` is `pending` and it has `out_of_order: true`. It is still applied, after the newer ones. This is the same with `--deployed`, and a deploy that applies one warns with `MIGRATIONS_OUT_OF_ORDER`.

Model changes no migration covers yet are a `models_not_migrated` warning after the table (on stderr; in `problems` with `--json`), with the `kirak db makemigrations` command to run: `kirak deploy` refuses them. When the models cannot be checked (a merge conflict in `models_snapshot.json`, a model file that is not valid JSON), the warning is `migrations_not_checked`, with the cause; the table and the exit code stay as they are. `kirak validate` gives the same warnings.

Without `--deployed` it reads the local database named in `kirak.json`. With `--deployed` it asks the deployment service which migration files the deployed database has applied, and compares them with `migrations/`, file by file:

- `applied`: the deployed database has applied this file.
- `applied (MODIFIED)`: the file changed after the deployed database applied it; a deploy refuses it (`migration_modified`) until it is put back.
- `pending`: the next deploy applies it.
- `missing locally`: the deployed database applied a version `migrations/` does not have; a deploy from this folder is refused (`migrations_behind`) until you pull it.

As text, the instance comes first: its live version and, when they differ, the version the database was last migrated to: the one whose migration files are exactly those the database applied (a rollback deploys an older version on the newer schema):

```text
Deployed: v3 (essential)
VERSION         NAME                    STATUS
20260801100000  20260801100000_initial  applied
20260802090000  20260802090000_tags     pending
```

`--json` gives `data.target`, `live_version`, `migrated_version` and `migrations` (`version`, `name`, `status`).

It needs a deploy to the target first, and `kirak login` (or the claim token an unclaimed deploy saved). Every target reports its database, Edge included; a project with no live deploy answers Studio's `NOT_DEPLOYED` (exit code 1).

---

### `kirak db diff`

Compares current models against another project directory to identify schema divergence:

```bash
kirak db diff --against ../staging-project
kirak db diff --against ../staging-project --json
```

---

### `kirak db reset`

Drops all tables and resets the database schema. **Strictly limited to development environments.**

```bash
kirak db reset --force
```

---

## AI Agent & Developer MCP Commands

### `kirak dev mcp`

Starts an internal Model Context Protocol (MCP) server over `stdio`. Designed for AI coding tools (Claude Code, Grok Build, Codex, Gemini/Antigravity).

```bash
kirak dev mcp
kirak dev mcp --read-only --features facts,debug
```

| Option | Description |
|---|---|
| `--features GROUPS` | Comma-separated tool groups to offer. Default: all three. |
| `--read-only` | Offer only the tools that change nothing: no `kirak_deploy`, `kirak_claim_code`, `kirak_login`, `kirak_logout`, `kirak_env_push`, `kirak_fmt` or `kirak_sdk_types`. |

| Group | Tools |
|---|---|
| `facts` | `kirak_project_info`, `kirak_catalog`, `kirak_schema`, `kirak_validate`, `kirak_env`, `kirak_migration_status`, `kirak_migration_preview`, `kirak_upgrade_check`, `kirak_fmt`, `kirak_sdk_types` |
| `debug` | `kirak_recent_errors`, `kirak_recent_requests`, `kirak_request_trace`, `kirak_recent_agent_runs`, `kirak_api_docs` |
| `deploy` | `kirak_deploy`, `kirak_deploy_options`, `kirak_claim_code`, `kirak_login`, `kirak_logout`, `kirak_env_push`, `kirak_logs` |

Each tool's definition takes room in the coding agent's context, so offer only the groups the work needs. An unknown
group is a usage error (exit code 2).

- Operates purely over standard input/output (`stdio`).
- Does not bind to network ports.
- Exposes tools to validate files, inspect schemas, check migrations, and read catalog facts.
- Runs one tool at a time, except `kirak_deploy`: other tools answer while a deploy runs.
- `kirak_login` with `api_key` checks the key with Studio before storing it: a key Studio refuses (401) is
  `API_KEY_REFUSED` and nothing is stored; any other failure is reported with its own code. With `KIRAK_API_KEY` set,
  the key is stored with the warning `API_KEY_IN_USE`: the environment variable is used instead of the stored key.
- `kirak_login` without `api_key` starts a browser login as `kirak login --no-wait` does and returns `pending` with
  the URL and code; `kirak_login` with `wait: true` (and an optional `timeout` in seconds, default 60) finishes it
  as `kirak login --wait` does.
- `kirak_deploy_options` (with optional `cloud` and `region`) returns where the logged-in account can deploy a new
  instance and what each costs, as `kirak deploy --options --json` does. It deploys and buys nothing.

---

### `kirak mcp inspect`

Inspects an MCP server definition (`mcp/*.json`) and estimates context token costs for LLMs:

```bash
kirak mcp inspect assistant
```

Output includes:
- Exposed tool names and schemas.
- Estimated prompt token consumption.
- Ready-to-copy client configuration blocks for Claude Code, Grok Build, VS Code, and Codex.

### `kirak mcp oauth-client add`

Adds an OAuth client to the project's database and prints its client ID. Clients register themselves unless `mcp.oauth.registration` is `closed` ([Sign-in with OAuth](../modules/mcp.md#sign-in-with-oauth)).

```bash
kirak mcp oauth-client add "Claude" --redirect-uri https://claude.ai/api/mcp/auth_callback
```

| Option | Meaning |
|---|---|
| `--redirect-uri` | Where the client takes the user after the sign-in: https, http on localhost, or an installed app's scheme. Repeat it for more than one. Required. |
| `--uri` | The client's website (https), shown to users. |
| `--json` | The client as JSON. |

It connects to the database in `kirak.json`, so run it where that database is reachable, after the migration that creates `auth_oauth_clients`. The client has no secret.

---

## Cloud Deployment Commands

### `kirak deploy`

Deploys the application directly to the Kirak deployment service and prints its public URL.

```bash
# Deploy (a project with one instance needs no flag)
kirak deploy

# A project with several instances: name the one to deploy, by name or id (a terminal asks)
kirak deploy --instance staging

# Choose the instance in a terminal even when the project has only one, or make a new one
kirak deploy --choose

# Choose where a first deploy runs (logged in)
kirak deploy --type edge
kirak deploy --type elastic

# Make a new instance of the project, named qa, and deploy to it
kirak deploy --instance qa --type essential

# An instance in your own cloud account (Agency plan), one of the clouds --options lists
kirak deploy --type own-cloud --cloud aws --region eu-west-1 --size t3.small

# See where this account can deploy and what each costs, then stop
kirak deploy --options

# The instance types your own Azure account offers in West Europe
kirak deploy --options --cloud azure --region westeurope

# Accept schema changes that drop tables or columns, without interactive prompt
kirak deploy --allow-data-loss

# Never ask (scripts, CI, agents under a PTY): a missing choice stops with data.needs
kirak deploy --no-input

# Return once the bundle is uploaded, with the job_id; then read the job's state
kirak deploy --no-wait --json
kirak logs --deploy JOB_ID --json

# JSON output envelope
kirak deploy --json
```

| Option | Flag | Description |
|---|---|---|
| `--instance` | `-` | Which of the project's instances to deploy, by name or id. Off a terminal, needed when the project has more than one. A name the project does not have, with `--type`, makes that instance. See [Which Instance a Deploy Goes To](#which-instance-a-deploy-goes-to). |
| `--choose` | `-` | Show the instance menu even when the project has one instance (a terminal only; off it, `INSTANCE_REQUIRED`). |
| `--type` | `-` | Where a new instance runs: `edge`, `essential`, `elastic`, `dedicated` (a dedicated server, with `--size`) or `own-cloud` (an instance in your own cloud, with `--cloud`). For a first deploy, or with `--instance NAME` the project does not have. Needs `kirak login`. Without it Kirak Studio takes the one type your plan includes, or keeps the upload as a draft for you to choose there; see [Where a New Instance Runs](#where-a-new-instance-runs). The CLI never buys an instance: a type that must be bought waits as a draft too. Ignored, with a `PLACEMENT_IGNORED` warning, on a deploy to an instance the project has. |
| `--size` | `-` | The size of a dedicated server (`--type dedicated`: its size name as `--options` lists it, for example `large`, in any case) or the instance type in your cloud (`--type own-cloud`, for example `t3.small`: any type your account offers, as `--options --cloud` lists them). |
| `--cloud` | `-` | Your cloud for `--type own-cloud`: one of the clouds `kirak deploy --options` lists. With `--options`, list the instance types your own account offers there. |
| `--region` | `-` | A region (a zone on Google Cloud) of your cloud for `--type own-cloud` or `--options --cloud`; the cloud's default when left out. |
| `--options` | `-` | Show where this account can deploy a new instance and what each costs, then stop. Needs `kirak login`; needs no project. |
| `--allow-data-loss` | `-` | Accept a schema migration that drops tables or columns without interactive confirmation. |
| `--no-wait` | `-` | Return once the bundle is uploaded and the secrets pushed, with `data.job_id` (exit code 0); see [Scripts, CI and Agents](#scripts-ci-and-agents). |
| `--no-input` | `-` | Never ask: no menu and no question. Also the environment variable `KIRAK_NO_INPUT` or `CI` set to a true value (`1`, `true`, `yes`, `on`); `--json` implies it. |
| `--discard-studio-changes` | `-` | Replace remote changes made in Studio outside this git repository with the local project state. Without it, a terminal asks when Studio refuses with `STUDIO_AHEAD`: `Get them` (the `git pull` to run, then deploy again) or `Replace them with this code` (deploys again with this flag); Enter cancels. Off the terminal path the refusal carries `data.needs`. |
| `--dir` | `-d` | Path to the project root directory. |
| `--json` | `-` | Output structured facts envelope. |

#### Progress and Result

`kirak deploy` lists its steps on stderr from the start. First its own: `Checking your project` (the Kirak version and
`kirak validate`), `Contacting Kirak Studio` (what the deploy asks Studio before the upload; a first deploy without a
login, or of a new project, asks nothing), `Saving your secrets` (only when there are secrets to push; on a first deploy, after the upload)
and `Uploading your project`. Then Studio's: `Checking your configuration`, `Checking database changes`, `Saving the
new version` and `Starting your app`. In a terminal
(stdin and stderr both a terminal, and nothing sets the no-input path) the list is live: the running step turns
an ASCII spinner (`| / - \`) and each finished step is marked `ok` with the time it took, such as
`Checking your configuration  5s`: the CLI's time for its own steps, Studio's for the others, and both together for
the upload. A question ends the list, and the steps after the answer start a new one. A step that stopped the deploy
is left without `ok`; an upload that waits as a draft ends the list with every step `ok` and no total time. While the
app starts, its row names what Studio is doing, such as `Starting your app (building the image)`. While Studio re-runs a job that failed on its side, the running row ends
`(retrying)`. Otherwise (a pipe, CI, `--no-input`, `--json`) each step is one plain
line as it starts, such as `Uploading your project...`, and each new thing the start does is an indented line,
such as `  building the image...`; a retry is the line `  Studio is retrying the job...`. When Studio finished the
deploy, the list ends with the total time, `Done in 41s.`, counted from the first step, or from the first step after
the last question. (When Studio sends no step times, its steps show none.)

```text
Checking your project...
Contacting Kirak Studio...
Saving your secrets...
Uploading your project...
Checking your configuration...
Checking database changes...
Saving the new version...
Starting your app...
Done in 41s.
```

The result goes to stdout:

```text
ok     Your app is live.
       URL            https://my-app.kirak.dev
       Instance       production
       Type           Essential
       Version        3
       Secrets saved  STRIPE_SECRET_KEY
hint   Commit .kirak/project.json so teammates and CI deploy to this app.
       .gitignore lists .kirak/deploy.json, this machine's deploy state: keep it out of git.
```

- `URL` is where the app answers. A request from Python's built-in `urllib` without a `User-Agent` header is
  refused there with `403` and `error code: 1010` before it reaches the app (the edge network's bot check, so it is
  not in the app's logs). Send any `User-Agent`, for example
  `urllib.request.Request(url, headers={"User-Agent": "my-script/1.0"})`. `requests`, `httpx`, curl and browsers
  are not affected.
- `Instance` is the instance deployed, by its name in `.kirak/project.json`, else the name Studio gives it (a preview
  has no `project.json`), else its id. A preview's `Expires` row says when Studio removes it unless it is claimed.
- `Type` is where it runs (`data.deployment.target`): without `--type`, the type Kirak Studio took. A preview has no
  such row.
- `View logs` gives the command for the running app's log lines, `kirak logs --app --instance NAME`, on an instance
  that has them (Essential, Elastic, a dedicated server or your own cloud; not Edge).
- `Secrets saved` lists the secrets Studio saved from `.env`; secrets it already had follow on one dim line, and
  secrets it refused on a `warn` line (see [Version Check and Secrets](#version-check-and-secrets)). `Data deleted` lists what a deploy with drops
  accepted deleted.
- A first deploy says to commit `.kirak/project.json` (a preview has none). When the deploy added
  `.kirak/deploy.json` to `.gitignore`, it says so (`data.gitignore_updated: true`).
- A preview adds `Claim link` and `Claim code` (see [Unclaimed Deploys and Claiming](#unclaimed-deploys-and-claiming)).
- When Studio attached the upload to a job it was already running for the same files, the step list says
  `These files are already deploying; following that deploy.` and the result says it is that deploy's result.
- When nothing changed since the last deploy, Studio answers with that deploy's job: the step list ends after the
  CLI's own steps, without a total time, and the
  result is one line, `Already live: version N. Nothing changed since the last deploy.`, with the URL. Secrets
  pushed then take effect at the next deploy that changes the app.
- Warnings follow the result on stderr, `MISSING_KEYS` first, then `UNCOMMITTED_CHANGES` (see
  [Warnings From the Deployment Service](#warnings-from-the-deployment-service)).

With `--json`, `data` has `project_id`, `version` and `url`, and when they apply: `instance_id` and
`instance_name`, `claim_url`, `expires_at`, `restricted` and `python_files`, `env_vars_pushed`,
`env_vars_kept`, `env_vars_refused`, `accepted_data_loss`, `first_deploy: true`, `gitignore_updated: true` (this deploy
added `.kirak/deploy.json` to `.gitignore`), `reused: true` (Studio's job for the same
files), `unchanged: true` (nothing changed: the deploy was a no-op) and `deployment` (the instance Studio deployed
to: `id`, `name`, `target`, `size`, `url`). The exit code is 0 for a deploy that
went live, warnings or not.

#### Files Sent

The bundle holds the project's code, config and text files at any depth: files ending in `.py`, `.json`,
`.txt`, `.md`, `.toml`, `.yaml`, `.yml`, `.ini`, `.cfg`, `.sql`, `.html`, `.htm`, `.jinja`, `.jinja2`, `.j2`,
`.css`, `.js`, `.csv` or `.xml`, plus `.gitignore`, `.gitattributes`, `.dockerignore`, `.editorconfig`,
`.python-version`, `Dockerfile`, `Procfile`, `Makefile`, `LICENSE` and everything under `.kirak/`. Never
sent: `.env` and every `.env.*`, `kirak.local.json`, `.kirak/deploy.json`, temporary `.kirak/*.tmp` files left by an interrupted write, compiled Python (`.pyc`, `.pyo`),
other file types (images, archives, databases), the folders `.venv/`, `venv/`, `__pycache__/`, `.git/`,
`node_modules/`, `logs/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `.tox/` and `*.egg-info/`, and a virtual environment of any
other name: a folder that holds a `pyvenv.cfg` file or, for conda, a `conda-meta/` folder. A symbolic link or junction whose target lies outside the project is never sent. The compressed
bundle may be at most the deployment service's upload limit, which Studio names when the CLI checks its version
(30 MB when it names none): a larger one is not uploaded (`BUNDLE_TOO_LARGE`, see [Deploy Errors](#deploy-errors)).

#### Where a New Instance Runs

A new instance, the first deploy of a project by a logged-in account or one more instance of a project, runs where
`--type` says. Each value is a type of instance the deployment service offers:

| `--type` | Runs on | Cost |
|---|---|---|
| `edge` | An Edge instance on Kirak Cloud, on plans that include it | Free. |
| `essential` | An Essential instance on Kirak Cloud: paused at its monthly allowance | Included while the plan has an instance of this type left, else an extra instance at its monthly price. |
| `elastic` | An Elastic instance on Kirak Cloud: usage past the allowance billed, never paused | As `essential`. An included instance is the plan's type; the other type is an extra. |
| `dedicated` | A dedicated server on Kirak Cloud, of the `--size` you name | The size's monthly price, on a paid plan. It never uses an included instance. |
| `own-cloud` | An instance Kirak creates in your own cloud account (the clouds `--options` lists) | Billed by your cloud account, never by Kirak: no wallet reserve and no included instance. Agency plan only. |

The CLI and the MCP tool never ask where an app runs and never buy an instance: Kirak Studio decides from the plan,
and the user does the rest there.

| Deploy to a new instance | What happens |
|---|---|
| `--type` names a type the plan includes, with an instance left | It goes live. |
| No `--type`, and the plan includes one type with an instance left | It goes live there; the result's `Type` row (`data.deployment.target`) names the type. |
| No `--type`, and the plan includes several types | A draft: choose the type in Kirak Studio. |
| An extra instance, a dedicated server, or a plan with no instance left | A draft: buy or upgrade in Kirak Studio. |
| `--type own-cloud` with no credentials for that cloud | A draft: add them in Kirak Studio. |

A draft holds the upload until you finish it at the link the deploy prints: see
[Drafts That Wait in Kirak Studio](#drafts-that-wait-in-kirak-studio). `--type`, `--size`, `--cloud` and `--region` are
then what Studio shows selected.

##### Your own cloud (`--type own-cloud`)

Kirak creates the server in your account, deploys to it the way it does to a dedicated server (your app's image,
Postgres on the server, migrations, a smoke test and a rollback) and deletes it when you delete the instance.

You add your cloud's credentials in Kirak Studio, never here: a deploy to a cloud Studio holds none for waits as a
draft, with `data.reason` `cloud_credentials` (see
[Drafts That Wait in Kirak Studio](#drafts-that-wait-in-kirak-studio)), and later deploys use the saved ones. Give the
account only the rights to create, read and delete instances and their network rules, and to list its instance types
(on AWS `ec2:DescribeInstanceTypes` and `ec2:DescribeInstanceTypeOfferings`). The CLI reads and sends no cloud
credential, and `kirak deploy` masks the value of any `KIRAK_HOSTING_*` variable it finds in the environment or `.env`.

`kirak deploy --options` lists each cloud as a row; `kirak deploy --options --cloud NAME [--region REGION]` adds that
cloud's regions and instance types, each default marked: the types your own account offers in that region, which
Kirak Studio reads with the credentials it holds (the folder's project's; outside a project, another project's of
yours): x86_64, 2 to 16 vCPUs and 2 to 64 GB, general-purpose families. When it cannot read them, the usual types are
listed with a `BYOC_SIZES_FIXED` warning. The new server is created in your cloud account, which bills you directly.
If Azure has no capacity for the type at that moment, the deployment service makes a similar one (the same vCPUs, at
least the memory) and the deploy says which, as a `BYOC_SIZE_SUBSTITUTED` warning. A deploy to your own cloud without
`--type own-cloud` never happens, unless you choose it for a draft in Kirak Studio, and an instance that already
deployed stays where it runs.

`kirak deploy --options` lists what this account can choose as a table: under a heading that names the
plan and its free included instances, each type with the flags that deploy there and its cost (what the plan includes first, then extras, bought in Kirak Studio), the dedicated
server sizes for sale with their monthly price and specs and, on the Agency plan, each of your clouds; then what is
not available, with the reason and where to get more instances. A dedicated server is named by its size (`--size
large`), never by the provider's server type or location. With `--json` the same as `data.targets`,
`data.dedicated` and `data.byoc`:

```text
Where a new instance can run (Pro plan: 1 included instance free):

  Type                    Flags                          Cost
  Essential               --type essential               Available, paused at its monthly allowance
  Elastic                 --type elastic                 $15.00/month, bought in Kirak Studio, usage past the allowance billed, never paused
  Dedicated server Large  --type dedicated --size large  $110.00/month, bought in Kirak Studio: 2 vCPU, 8 GB RAM, 80 GB disk
  Edge                    -                              not available. Your plan's included instances are all in use.

More instances: upgrade your plan or buy one in Kirak Studio, https://studio.kirak.io/billing
```

With `--json`, each row of `data.targets` keeps the deployment service's `target` and adds its `type` (the
`--type` value); `data.dedicated` and `data.byoc` add `type` (`dedicated`, `own-cloud`). `data.dedicated.sizes`
are the deployment service's rows: `--size` takes a row's `size` (`large`), and `data.dedicated.location` is the
country the server runs in.

- **Edge's own limits** (requests a day, database size) are named in its row, and when the included instances are all
  in use the reason names the apps holding them. The last line links the Studio page for upgrading (Studio's address
  when it names none); a refusal that sends you to Studio (a plan or wallet limit, a database quota, a server that is
  gone) prints that page's link the same way, and `data.url` carries it in the problem's details.
- **A deploy to an instance the project has** does not move it: `--type`, `--size`, `--cloud` and `--region` are
  not sent, and the deploy warns `PLACEMENT_IGNORED`.
- **A project this account cannot deploy** (deleted, or the account has no developer role on it) is
  `PROJECT_NOT_FOUND`, naming the project id from `.kirak/project.json` and the account in use (the email Studio
  named at login, or "the account of KIRAK_API_KEY"): log in with the right account (with
  `KIRAK_API_KEY` set, its key is the one in use), ask the owner for developer access, or remove
  `.kirak/project.json` to deploy as a new project. The CLI never clears the file itself: it is committed.
- **Without a login,** `kirak deploy` makes the unclaimed preview described below, which has no choice.
  `--type` then fails with `NOT_LOGGED_IN`. A folder that already names a project (a committed
  `.kirak/project.json`, for example a teammate's clone, or a claimed preview) is not made a preview: it stops before
  the upload with `NOT_LOGGED_IN`, "This folder deploys to project ID, and this computer is not logged in.", and
  `next` `kirak login --no-wait`.
- **A bad combination** (a `--type` that is not one of the five, `--type dedicated` without `--size`, `--size`
  with a type other than `dedicated` or `own-cloud`, `--size`, `--cloud` or `--region` without `--type`) is
  `BAD_HOST`, found before anything is validated or uploaded. `--type own-cloud` without `--cloud`, and `--cloud`
  or `--region` with another type, are `BAD_HOST` too. A cloud, size or region that is not offered is refused by the
  deployment service with the list to choose from.
- **MCP tool:** `kirak_deploy` takes `type`, `size`, `cloud` and `region`, with the same rules. It never buys an instance.

#### Drafts That Wait in Kirak Studio

When Studio cannot deploy a logged-in upload at once, because the user first has something to do in Kirak Studio, it
keeps the upload on a draft instance. The deploy ends there, with exit code 1 and `DRAFT_WAITING`:

```text
       Secrets saved  STRIPE_SECRET_KEY
error  Uploaded to the draft instance 'staging': it waits for you in Kirak Studio.
       Buy the instance in Kirak Studio: https://studio.kirak.io/projects/ID/instances?draft=ID
       Studio deploys it when you finish and emails you once it is live.
       It is deleted 2026-12-24 14:05 (in 48 h) unless finished.
       Code: DRAFT_WAITING
```

| `data.reason` | What to do at the link |
|---|---|
| `purchase` | Buy the instance, or upgrade the plan. |
| `choose_type` | Choose where it runs. |
| `cloud_credentials` | Add the credentials of your cloud. |

- The draft holds the code and the secrets pushed. Studio deploys them as soon as you finish; there is nothing to run
  here. With `--json`, `data` has `status` (`draft_waiting`), `reason`, `project_id`, `instance_id`, `instance_name`,
  `draft_url` and `expires_at` (UTC), and `env_vars_pushed`, `env_vars_kept`, `env_vars_refused` and
  `gitignore_updated` when they apply. `--no-wait` and the Dev MCP `kirak_deploy` tool give the same result.
- Studio's `.kirak/project.json`, which lists the draft, is written before the deploy ends. Another `kirak deploy`
  replaces the draft's code and the secrets an earlier deploy pushed, keeps its link and starts its time again. A secret
  set in Studio keeps its value there.
- A draft not finished in time is deleted with its code and secrets, and so is a project that has nothing else: a deploy
  from the folder is then `INSTANCE_NOT_FOUND` or `PROJECT_NOT_FOUND` (remove `.kirak/project.json` to deploy it as a
  new project).
- Once you finished it, the next `kirak deploy` from the same folder updates the app, also when the code was not
  committed: the CLI keeps the upload's hash in `.kirak/deploy.json` (`draft_bundle`) and names it, so Studio knows the
  version it became. From another copy of the project, `DEPLOY_AHEAD` applies as after any deploy.
- `kirak logs` has nothing to show for a draft: `JOB_NOT_FOUND`, with the hint that it is not deployed yet.
- A preview made without a login never waits as a draft.

#### Which Instance a Deploy Goes To

A project can have several instances (for example `production` and `staging`), each with its own service,
database, secrets and address. A first `kirak deploy` makes the project and its first instance; more are made in
Kirak Studio (Add instance) or by `kirak deploy` (see "A new instance" below).

`.kirak/project.json` (commit it) holds the project's id and its instances, keyed by instance id:

```json
{
  "project_id": "0193f7a2-...",
  "instances": {
    "0193f7b0-...": {"name": "production", "type": "essential", "key": "p4x7qd"},
    "0193f7c4-...": {"name": "staging", "type": "elastic", "key": "l8shrm"}
  }
}
```

`key` names the instance's own settings file, `kirak.<key>.json` (see
[Settings of One Deployed Instance](configuration.md#settings-of-one-deployed-instance-kirakkeyjson)); a deploy sends
these files too.

Kirak Studio writes this file; the CLI writes Studio's text as it is and never edits it. Studio also pushes it to
the project's connected repository after a deploy and whenever an instance is added, renamed or deleted, so a
clone or a CI job deploys to the same project. A file without `project_id` (for example one an older CLI wrote)
is refused with `PROJECT_JSON_INVALID` rather than read as "no project", which would make a second project.

- **Which instance:** each logged-in `kirak deploy` reads the project's instances from Studio first. With one
  instance it deploys there (`--choose` asks anyway); with several, `--instance NAME` (or its id) names one. Without
  it a terminal asks, listing each instance with its type and address, drafts marked `Draft`, then `New instance`:

  ```text
  hint   Which instance should this deploy go to?
         1) production    Essential, https://my-app.kirak.dev
         2) staging       Elastic, Draft
         3) New instance  deploy this app to one more instance
  Choose 1-3 (Enter to cancel):
  ```

  Off the terminal path nothing is deployed: `INSTANCE_REQUIRED`, with the instances in the message and, with
  `--json`, in `data.instances` and as choices (`--instance NAME`, or the id when two share a name) in
  `data.needs`. `--choose` off the terminal path is `INSTANCE_REQUIRED` too. `--instance` needs a login and an
  existing project: a first deploy makes the first instance, named from `kirak.json`.
- **Names and case:** `--instance` takes an instance's id, or its name in any case (`--instance staging` finds
  `Staging`), here and for `kirak logs`, `kirak db status --deployed`, `kirak env push` and `kirak instance-type`.
  When names differ only in case
  (`Staging` and `staging`), the exact name is needed; a name that matches neither exactly is `INSTANCE_REQUIRED`
  with their ids.
- **A new instance:** `New instance` in the menu asks its name; `--instance NAME --type TYPE`, with a
  name the project does not have, does the same without asking, on the type named. The CLI makes the instance as a draft in Studio,
  writes Studio's `.kirak/project.json` (which now lists it), then deploys to it. The name is a label: the
  address still comes from the `kirak.json` title. A rerun after an interrupted or refused deploy finds the draft
  by its name and deploys to it, so no second one is made; nor does a name in another case (`--instance qa --type
  elastic` with an instance `QA` deploys to `QA`). `--instance NAME` without `--type`, for a name the
  project does not have, is `INSTANCE_NOT_FOUND`; its message names `--instance NAME --type TYPE`.
- **After the deploy:** the CLI writes Studio's current `.kirak/project.json`. If that fails, the deploy still
  succeeded and warns `PROJECT_JSON_NOT_UPDATED`; the next deploy writes it. A logged-in first deploy writes the
  file as soon as Studio accepts the upload, so an interrupted run deploys to the same project and instance when
  run again; if Studio's answer has no usable file, the run stops with `PROJECT_JSON_INVALID` (the deploy goes
  on in Studio).
- **Secrets:** the secrets a deploy pushes from `.env` go to the instance deployed.
- **The instance's settings:** Studio checks them before it deploys. Missing keys or settings errors stop the
  deploy with `NEEDS_ATTENTION`, naming the missing keys and each error; its `hint` names the Studio page to fix
  them on and its `next` the deploy to run once they are fixed.
- **An instance that must be bought**, or whose type is not chosen yet, waits as a draft with the upload (see
  [Drafts That Wait in Kirak Studio](#drafts-that-wait-in-kirak-studio)).
- **An unclaimed preview** (no login) has one instance and no `.kirak/project.json`: its project id is kept in
  `.kirak/deploy.json` with its claim token.

`kirak env push` and `kirak instance-type` take `--instance` the same way, from the instances in
`.kirak/project.json`, and so do `kirak logs` and `kirak db status --deployed`. The Dev MCP
`kirak_deploy`, `kirak_env_push` and `kirak_logs` tools take the instance as `instance`.

#### Unclaimed Deploys and Claiming

Without `kirak login` (or `KIRAK_API_KEY`), `kirak deploy` still deploys: it creates an unclaimed instance on
Kirak's hosting, with no account or email. The result then has, besides the public URL:

- `Claim link`: the page where you claim the instance. Sign in there and enter the claim code to make it yours;
  an unclaimed instance is temporary.
- `Claim code`: the code itself in a terminal; anywhere else (a pipe, CI, `--no-input`) the command that shows
  it, `kirak deploy claim-code`, since anyone with the link and the code can claim the app.
- `Expires`: when the unclaimed instance stops, in this machine's local time with the time left (`2026-12-18 13:14 (in 59 min)`), only when the deployment service sends it. `--json` keeps the service's UTC time in `data.expires_at`.
- `Claim it to keep it`: claiming it also logs this machine in. The claim link carries a login code (`?device=`),
  and the claim page, with your consent and a confirmation code as for `kirak login`, approves it: the next`n  `kirak` command finds the login and stores it, so no `kirak login` is needed.
- A warn line when the project has custom Python, which an unclaimed instance does not run: custom endpoints
  answer 403 `INSTANCE_NOT_CLAIMED`, and hooks, tools and tasks don't run until it is claimed.

With `--json`, these are `data.claim_url`, `data.expires_at`, `data.restricted` and `data.python_files`; the
claim code is never in it (use `kirak deploy claim-code --json`). Redeploying from the same
folder updates the same instance until it is claimed. The CLI keeps the claim token and code in
`.kirak/deploy.json` (gitignored; never commit it: if git tracks it, `kirak deploy` warns `DEPLOY_JSON_TRACKED` with the `git rm --cached` command), with the preview's project id. After the claim, the first logged-in deploy writes `.kirak/project.json` (commit it).
A machine has one unclaimed preview at a time: until it is claimed or expires, `kirak deploy` without a login from
another folder stops before the upload with `PREVIEW_PENDING`, whose `hint` names that preview's folder and claim
link. The CLI asks the deployment service whether that preview was claimed; when it cannot be asked, the preview
counts until its hour is up. A logged-in deploy has no such limit. One address can create a limited number of unclaimed instances an hour; past it, `kirak deploy` reports
`RATE_LIMITED` with the wait (`Try again in N min.`) and `kirak login --no-wait` as `next`: a logged-in deploy has no such limit. After the claim, deploy with `kirak login`: without a login, `kirak deploy` stops with `NOT_LOGGED_IN`. The lifetime of an unclaimed instance and the free tier's terms are
at [kirak.io/deploy](https://kirak.io/deploy).

- **Expired:** a redeploy of an expired preview stops with "Your preview expired; local files are not affected."
  (`PROJECT_NOT_FOUND`, or `JOB_NOT_FOUND` when it expired during the deploy) and clears the claim state: run
  `kirak deploy` (`next`) for a new one.
- **Claimed, deployed without a login:** the claim token no longer works (`NOT_LOGGED_IN`, "This preview has been
  claimed into an account."; Studio's `reason` `claimed`); log in with the account that claimed it (`next`:
  `kirak login --no-wait`), then deploy again. A token that is not the project's (a copied folder) is
  `NOT_LOGGED_IN` too, "The claim token is not valid for this project", and says nothing of a claim.
- **Logged in before claiming:** a logged-in deploy (or one with `KIRAK_API_KEY`) of a folder whose preview is not
  claimed yet stops before the upload with `PREVIEW_NOT_CLAIMED`. Its `hint` names the claim link: claim the preview
  there with the code from `kirak deploy claim-code` (`next`), then run `kirak deploy` again. Where a claimed preview
  goes depends on your plan: Hobby keeps it on Edge, Pro moves it to Essential and Startup or Agency to Elastic. When
  the plan has no room for it, the claim page offers an extra instance, an upgrade, or cancel.
- **No deploys without a login:** a Kirak Studio that takes deploys only from an account refuses with
  `STUDIO_UNAVAILABLE`; `next` is `kirak login --no-wait`.

#### `kirak deploy claim-code`

Shows the 8-character claim code (`XXXX-XXXX`) of this folder's unclaimed deploy. After five wrong codes the claim locks;
`--new` makes a new code, which unlocks it.

```bash
# Print the claim code: "ok     Claim code: K7QM-3XRD"
kirak deploy claim-code

# Make a new claim code
kirak deploy claim-code --new

# JSON envelope: {"claim_code", "rotated"}
kirak deploy claim-code --json
```

| Option | Flag | Description |
|---|---|---|
| `--new` | `-` | Make a new claim code (the old one stops working) and reset the five-try lockout. |
| `--dir` | `-` | Path to the project root directory. |
| `--json` | `-` | Output structured facts envelope. |

Exits with code 1 when the folder has no unclaimed deploy (`NO_UNCLAIMED_DEPLOY`: already claimed, once a deploy has learned it, or never
deployed) or, with `--new`, no claim token (`NO_CLAIM_TOKEN`), no project id in `.kirak/` (`NO_PROJECT`), an instance that has
expired or is gone (`PROJECT_NOT_FOUND`: deploy again for a new one), Studio cannot be reached (`STUDIO_UNREACHABLE`), or Studio refused the
new code (Studio's own code, such as `NOT_ALLOWED`, with its message; `STUDIO_ERROR` when the answer has none). `--new` saves the new
code locally only after Studio has accepted it: on any failure the old code stays and still works. The Dev MCP `kirak_claim_code` tool
runs the same code and returns the same envelope. Without `--json` a failure is printed as an error block on stderr
(the cause, then `Code: X`), and the code as an `ok` line on stdout.

#### Migrations Before a Deploy

A deploy changes the database only with the files in `migrations/`. `kirak deploy` therefore checks, before it uploads
anything or asks a question, that every model change has a migration, as `kirak db makemigrations --check` does. One
that has none stops the deploy with `models_not_migrated`, whose hint is the command to run; each change a migration
cannot make safely follows as `unsafe_change`. The check runs once the project validates. A new project needs its
first migration before its first deploy.

#### Data-Loss Protection Workflow

A deployment whose pending migration files drop tables or columns is stopped before anything changes on the server,
although `kirak db makemigrations` already asked: that answer was about the local database, this one is about the live
data. The drops are the ones the files' `-- + DROP:` header lines name, which `makemigrations` writes; a drop
written by hand without its line is not asked about.

- **Interactive Terminal:** The CLI lists each table and column at risk ("This update permanently deletes data from your live database:") and asks, with `1) Keep the data (recommended)` first and `2) Delete the data and deploy` (cannot be undone) second. Keeping the data, or Enter, cancels (`CANCELLED`, "Cancelled. Nothing was deployed.", with the hint "Your live app and its data are unchanged.", exit code 1). Choosing 2 deploys again with the drops accepted, to the same instance.
- **Off the terminal path (`--json`, `--no-input`, CI, or no terminal):** The CLI refuses the deployment with `DATA_LOSS_BLOCKED`, one problem per dropped table or column, and `data.needs` offering `--allow-data-loss`, unless `--allow-data-loss` was passed.
- **MCP Tool:** The `kirak_deploy` MCP tool never accepts data loss on its own: it stops with `DATA_LOSS_BLOCKED` and the same `data.needs`. Passing `allow_data_loss` (only after the user agreed) deploys with the drops accepted.

When a deploy went ahead with drops accepted, the result names what it deleted: a `Data deleted` row, and
`data.accepted_data_loss` with `--json` (`["column posts.summary", "table drafts"]`). A deploy that dropped nothing has neither.

#### Version Check and Secrets

Before building the bundle, `kirak deploy` checks that the installed Kirak is the version the deployment
service deploys; a different one is `KIRAK_VERSION_MISMATCH`, whose `next` installs the service's version
(`pip install kirak==X`; uv, pipx or poetry users run their own installer). An older CLI then runs
`kirak upgrade --apply` to bring the project to that version; for a newer CLI the hint says that a `kirak_version`
in `kirak.json` newer than X means the project files were written for a Kirak the service does not run yet. When
the service answers without its version (`STUDIO_VERSION_UNKNOWN`), the deploy goes on with a warning. The project
is checked at the same time, so a version problem and the project's own problems are reported together. A newer Kirak
on PyPI is never a deploy problem: the [update notice](#update-notice) says so on every command.

`kirak deploy` pushes the provider secrets in `.env` (the ones `kirak env push` sends), except the auth keys
(`KIRAK_AUTH_*`) and `KIRAK_SCHEDULER_TICK_TOKEN`: the deployment service sets its own for each instance, so the
local ones are never used there. A redeploy pushes them
before the upload, so the deployment sees them when it checks the secrets the project needs; a first deploy
pushes them after the upload has created the project. The push is best effort: a failure is an `ENV_PUSH_FAILED`
warning naming Studio's answer, and the deploy goes on. When Studio then refuses the upload too (a claimed preview, an expired login), only the upload's error is shown. Studio keeps a secret it already has: those names are listed on one dim line,
`Secrets already set in Studio, kept as they are there (change them in Studio)` (`data.env_vars_kept` with
`--json`). A value Studio refuses, empty or over its size limit, is a `warn` line that names the reason,
`Secrets Studio did not save: BIG_KEY (over its 64 KB limit).` (`data.env_vars_refused`, each
`{name, reason, limit_bytes}`); `kirak env push` applies the same rule, so there is nothing to retry.

A deploy the wallet cannot cover is refused at the upload with `WALLET_SHORT`: the deployment service's text
(the missing amount for the owner; for a developer, to ask the owner to top it up), followed by
"Nothing was reserved." No money is taken and nothing is deployed.

#### Warnings From the Deployment Service

A deploy that goes live can still come back with warnings: `kirak validate` warnings the service found, and the service's own, such as a feature the target cannot run (on the Kirak free tier: a `local` storage instance, a `transaction()` call, a host setting its network does not allow) or a `.env` key it did not keep. They are listed after the result (in `problems` with `--json`) and do not change the exit code. `MISSING_KEYS` (keys the project needs are not set in Studio) comes first, never merged with other warnings, with the hint that the app is live but the parts that use those keys will fail: add them in Studio or run `kirak env push`. `UNCOMMITTED_CHANGES` follows it on its own line: "Deployed from uncommitted code: commit and push it, or teammates' next deploy stops with DEPLOY_AHEAD and git pull cannot fix it". The service's other warnings (`ENV_FILE_IGNORED`, `ENV_FILE_UNREADABLE`, `SCHEDULER_SEED_FAILED`, `DATA_BROWSER_NOT_CONNECTED`, `MIGRATIONS_OUT_OF_ORDER`, ...) print once per code with their count, described in [Problem Codes](problem-codes.md).

#### When Studio Cannot Be Reached

Any network failure (refused or timed-out connection, a proxy error, a dropped connection) before the bundle is
uploaded stops the deploy with `STUDIO_UNREACHABLE`: at the version check, before anything is built, when a quick
probe and a second, patient one both fail ("Kirak Studio cannot be reached right now"), which `kirak deploy --options`
reports the same way; when it asks for the project's instances; and at the upload ("Studio cannot be reached; nothing
was deployed") after three upload attempts. Nothing was deployed and the live app is not affected: run the command
again once Studio answers (`next`). When `SSL_CERT_FILE` names a file that is missing or is not a certificate file,
the deploy stops with the same code and names the file. If the sizes of your own cloud cannot be read, the usual sizes
are shown instead.

After the upload, the deploy runs in Studio whether or not the CLI is still watching. A lost connection while
waiting for the result is retried; if Studio stays out of reach for ten polls in a row, `kirak deploy` stops with
`POLL_FAILED`, says the deploy may still be running and names `kirak logs --deploy JOB_ID --follow` to follow it
(also the problem's `next`). A deploy that has not finished after 15 minutes stops the same way with
`JOB_TIMEOUT`. A refusal Studio sends while the CLI waits (an expired login, a revoked claim token, an unknown job)
stops it at once with Studio's code. On an unclaimed deploy, `JOB_NOT_FOUND` means the preview expired during the
deploy and `NOT_LOGGED_IN` that its claim token is no longer valid (the preview was claimed, or the token is not the
project's); either way the dead
claim state is removed from `.kirak/deploy.json`, as when the upload is refused the same way.

A `DEPLOY_AHEAD` refusal (a newer deploy this code does not include) names the pull of the current branch, for
example `git pull origin develop`, in its message and in `next`.

#### Deploy Errors

Every refusal prints as one error block: the cause, what to do (the problem's `hint`), the command to run next
(`next`) and its code. A code the CLI does not know keeps the service's message and code; after the upload its hint
says whether a version was saved. The codes and their blocks:

| Code | What to do |
|---|---|
| `DEPLOY_IN_PROGRESS` | Another deploy of the app is running, from the CLI or Studio's Deploy button: `next` follows it (`kirak logs --follow`); deploy again once it has finished. While the redeploy that follows a claim runs, the hint says to deploy again in a minute or two, with no `next`. |
| `MOVE_IN_PROGRESS` | The app is moving to a new host (for example after a claimed preview moves off Edge); a move can take some minutes and the instance's page in Kirak Studio shows it. Deploy again when it has finished. |
| `WALLET_SHORT` | Top up the wallet in Kirak Studio, then deploy again. At the upload nothing was reserved; after it (`DEPLOY_FAILED` with that reason) the plan or wallet changed since the purchase. |
| `INSTANCE_LIMIT` | The plan does not allow it: upgrade the plan or free an instance in Kirak Studio, then deploy again. |
| `DRAFT_WAITING` | Not a refusal: the upload waits on a draft instance. Finish it at the link; see [Drafts That Wait in Kirak Studio](#drafts-that-wait-in-kirak-studio). |
| `INSTANCE_NOT_FOUND` | Deploy to one of the instances the message lists, with `--instance NAME`, or make the instance named with `--instance NAME --type TYPE`. |
| `DATABASE_QUOTA_EXCEEDED` | Free space in the database, or upgrade the plan in Kirak Studio. |
| `BUNDLE_TOO_LARGE`, `PAYLOAD_TOO_LARGE` | The compressed bundle is over Studio's upload limit (30 MB unless Studio names another). `kirak deploy` checks it before the upload and stops with `BUNDLE_TOO_LARGE`, nothing uploaded; the hint names the largest bundled files and folders (a folder by its bundled files' total, uncompressed). Move or delete large files. Only the files Kirak bundles count, compressed. |
| `BYOC_CLOUD_REFUSED` | Your cloud did not accept the credentials: check them in Kirak Studio, then deploy again. |
| `SERVER_GONE`, `SERVER_UNREACHABLE` | Check the server on the instance's page in Kirak Studio. |
| `NOT_ALLOWED` | Ask the project's owner for developer access, or log in with an account that has it. |
| `PROJECT_NOT_FOUND` (logged in) | The project does not exist or this account cannot deploy it: log in with another account, ask the owner for developer access, or remove `.kirak/project.json` to deploy as a new project. |
| `NOT_LOGGED_IN`, `SESSION_EXPIRED` | Log in (`next`: `kirak login --no-wait`), then deploy again; after the upload the deploy may still finish (`kirak logs --deploy ID`). With `KIRAK_API_KEY` set the message says to set a valid key: no login is advised, since the key wins over it. |
| `DEPLOY_FAILED` | Whose problem it is: the app's (it did not start or failed its smoke test; its last lines say why, and a missing module is named), another cause in the project or account that the service's message names (dependencies, secrets, a migration: `next` is `kirak db status --deployed`, or `kirak env` for invalid keys), the user's own server (dedicated or own cloud), or Kirak's, only for a reason outside the service's list of developer causes ("not in your project": deploy again later). Interrupted by Studio (`STOPPED`): deploy again. |
| `INTAKE_FAILED` | Studio could not process the deploy: deploy again (`next`). |
| `CONFIG_NOT_ALLOWED` | For `local` storage on an instance with no disk of its own, the hint names the storage instances: use a cloud storage provider in `kirak.json` `storage.providers`. For a project an Edge instance cannot run (Studio's reason `edge_unsupported`), the message names what Edge lacks and the hint links Studio's upgrade page; nothing was saved. |
| `VALIDATION_FAILED` | "Your project has N problems to fix before it can be deployed.": `kirak validate` found errors, before the upload or in the service's job (N is the service's `total` when it sends only the first 100). The problems follow the block in text under one heading per file, as `kirak validate` prints them, and in `problems` with `--json`, each as a problem of its own. To check again without deploying, run `kirak validate` (`next`). |
| `UNSUPPORTED_KIRAK_VERSION` | Install the Kirak version the service deploys (see the version check above). |

Links to Studio pages appear only when the service sends them.

#### Scripts, CI and Agents

**When the CLI asks.** A menu or a question runs only when stdin and stderr are both a terminal and none of these
is set: `--json`, `--no-input`, `KIRAK_NO_INPUT` or `CI` set to a true value. Some agent tools run commands under a
pseudo-terminal, where a menu would wait forever: set `KIRAK_NO_INPUT=1` there. Off the terminal path, nothing
asks: a stop where the user must choose returns `data.needs`.

**`data.needs`.** `INSTANCE_REQUIRED`, `DATA_LOSS_BLOCKED` and `STUDIO_AHEAD` carry one shape in
`data` (next to the keys they already had, such as `data.instances`), and exit 1:

```json
{
  "needs": {
    "code": "INSTANCE_REQUIRED",
    "question": "Which instance should this deploy go to?",
    "choices": [
      {
        "label": "staging (elastic)",
        "flags": ["--instance", "staging"],
        "params": {"instance": "staging"},
        "available": true,
        "reason": null,
        "price": null,
        "run_first": null
      }
    ]
  }
}
```

`code` is the problem's code and `question` is for the user. Each choice has a `label` for the user, the `flags`
to add to `kirak deploy` to take it, the same as `params` of the Dev MCP `kirak_deploy` tool, whether it is
`available` (else `reason` says why), its monthly `price` when it is bought (else `null`), and `run_first`, a command
to run before deploying again (`git pull` for `STUDIO_AHEAD`), else `null`. Show the question and the choices to
the user, run the chosen one's `run_first`, then run the deploy again with its flags.

**`next`.** A stop with one command to run names it in the problem's `next`: `kirak login --no-wait` for
`NOT_LOGGED_IN` and `SESSION_EXPIRED` (not when `KIRAK_API_KEY` is the login refused), `kirak logs --deploy ID
--follow` for `POLL_FAILED` and `JOB_TIMEOUT`, the pull of the current branch for `DEPLOY_AHEAD`, `kirak deploy` for
an expired preview, for `NEEDS_ATTENTION` once its settings are fixed and for `STUDIO_UNREACHABLE`,
`kirak deploy claim-code` for `PREVIEW_NOT_CLAIMED`, and the install of the service's version for
`KIRAK_VERSION_MISMATCH`. A problem's `hint` says what to do in words; it is for people and its wording may change.
See [Deploy Errors](#deploy-errors).

**`--no-wait`.** A deploy can take minutes, longer than an agent's command timeout. `kirak deploy --no-wait`
validates, uploads and pushes the secrets, then returns at once with exit code 0: `data.status` `running`,
`data.job_id`, `data.project_id`, `data.instance_id` when known, `data.url` on a redeploy (the instance's address,
from the deployment service's instance list), `data.claim_url` and `data.expires_at` for a
preview, and a
`DEPLOY_RUNNING` warning whose `next` is `kirak logs --deploy JOB_ID --json`. That command answers at once with the
job's state; run it again until the state is `validated`, `rejected` or `failed`. The Dev MCP `kirak_deploy` tool
takes `wait: false` for the same. A data-loss refusal then shows in the job's result, not as a question. The CLI
keeps the job's id in `.kirak/deploy.json` (`pending_job`) until it knows the version the job saved; the next
`kirak deploy` from the folder asks the deployment service for it and builds on that version, so it is not refused
with `DEPLOY_AHEAD`. The same holds for a deploy stopped with Ctrl+C or a lost connection after the upload.

**Cancel and Ctrl+C.** Declining a question or the menu exits 1 with `CANCELLED`: "Cancelled. Nothing was
deployed." Ctrl+C exits 130 with the same line before the upload. After the upload the deploy goes on in Studio,
so Ctrl+C says so and names `kirak logs --deploy JOB_ID --follow` (with `--json`: a `CANCELLED` problem with that
`next`).

---

### `kirak logs`

Fetches a deployment's result from Studio (the newest by default, whether `kirak deploy` or Studio's Deploy button
started it), or the running app's recent log lines with `--app`.

```bash
# The newest deployment's result for production (default)
kirak logs

# One deployment: the job_id that `kirak deploy` printed
kirak logs --deploy 0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90

# Wait for a deployment to finish, printing each step
kirak logs --follow

# The running app's last 200 log lines (not on an Edge instance)
kirak logs --app --lines 200

# Output as structured JSON envelope
kirak logs --json
```

| Option | Flag | Description |
|---|---|---|
| `--deploy` | | Deploy job ID (the `job_id` from `kirak deploy`). Default: the newest deployment. |
| `--follow` | `-f` | Poll every 2 seconds until the deployment stops (`validated`, `rejected` or `failed`), printing each step to stderr in the words of `kirak deploy`'s step list (`Waiting to start`, `Checking your configuration`, `Starting your app (building the image)`, then `Deployed`, `Refused` or `Failed`), then show the result. Gives up with `FOLLOW_TIMEOUT` after 30 minutes. |
| `--app` | | Show the running app's recent log lines instead of a deployment's result. Not on an Edge instance. Cannot be combined with `--deploy` or `--follow`. |
| `--lines` | `-n` | With `--app`: how many lines, 1-500 (default 100). |
| `--instance` | | Which of the project's instances, by name or id (as `.kirak/project.json` lists them). Needed when the project has more than one (`INSTANCE_REQUIRED`). Not used with `--deploy`: a deploy job names its own instance. |
| `--dir` | `-d` | Path to the project root directory. |
| `--json` | `-` | Output structured facts envelope (see below). |

- **Displayed Information:** A key/value block with the deployment's current `State` (`queued`, `validating`, `validated`, `rejected` or `failed`), where it came from (`From`: `kirak deploy` or `Studio (Deploy button)`; `data.source` `cli` or `studio` with `--json`), active `Step`, deployed `Version`, live `URL` and timestamps (`Started`, `Finished`); then its validation problems and warnings as `error` and `warn` lines (see [Labels](#labels)), and the error that stopped it as an error block: Studio's message, the reason, and its code. With `--follow`, each state and step is a `hint` line on stderr, the last one `ok` (`validated`) or `error` (`rejected`, `failed`).
- **A failed app:** When a paid deployment's new revision does not start (`START_FAILED`) or fails its smoke test (`SMOKE_FAILED`), the error carries the app's last log lines (up to 100) in `error.details.logs`, each `{timestamp, level, message}`, and `kirak logs` prints them, dimmed on a terminal, under "App output". The failed `kirak deploy` prints them too, and with `--json` returns them as `data.logs` (`data` is otherwise `null` on a failed deploy).

```text
State:    failed
From:     kirak deploy
Step:     deploying
Version:  3
Started:  2026-10-22T17:00:00Z
Finished: 2026-10-22T17:00:42Z

error  Version 3 is saved but did not go live
       Reason: START_FAILED
       Code: DEPLOY_FAILED

App output (last 1 lines):
  2026-11-17T10:00:00Z ERROR ModuleNotFoundError: No module named 'pandas'
```
- **JSON records:** `--json` adds `records`, one list of `{timestamp, stage, level, message}`: the validation problems (`stage` `validate`), the warnings (`deploy`), the error (the step it stopped at), and the failed app's lines (`runtime`). With `--app`, `data.lines` holds the lines as Studio sent them (`timestamp`, `level`, `logger`, `message`, `request_id`) and `records` the same lines with `stage` `runtime`.
- **Authentication:** Requires an active session (`kirak login` or `KIRAK_API_KEY`) or an active deployment claim token stored in `.kirak/`.
- **A deploy still running:** With `--deploy ID`, a deployment that has not finished is also read from the job endpoint the deploy polls, so `kirak logs --deploy ID --json` answers at once with its current state and step, and `retrying: true` while Studio retries it. A job Studio gave up on is `failed` with the error `INTAKE_FAILED`. Call it again until the state is `validated`, `rejected` or `failed`.
- **Errors:** Exit code 1, with Studio's own code and message when it answered with one: `NO_PROJECT` if `kirak deploy` has not been run for the project, `JOB_NOT_FOUND` if no deployment records exist (or none with the `--deploy` ID), as for a draft not yet finished in Kirak Studio, `NOT_LOGGED_IN`, `SESSION_EXPIRED`, `STUDIO_UNREACHABLE`. With `--app`: `APP_LOGS_UNSUPPORTED` on an Edge instance and `LOGS_UNAVAILABLE` when the logs cannot be read right now. An empty `--deploy` ID is the usage error `BAD_DEPLOY_ID` (exit code 2).

---

### `kirak instance-type`

Shows a paid app's instance type, or switches a paid extra instance between Essential (one replica, paused past its allowance) and Elastic (up to 10 replicas, extra usage billed):

```bash
# The current type, its price and rule, and what it can switch to
kirak instance-type

# Switch an extra instance to Elastic (asks first, showing the new price)
kirak instance-type elastic

# Without the question: required with --json or without a terminal
kirak instance-type essential --yes --json
```

| Option | Flag | Description |
|---|---|---|
| `TYPE` | | `essential` or `elastic`. Omit it to show the current type. |
| `--instance` | | Which of the project's instances, by name or id (as `.kirak/project.json` lists them). Needed when the project has more than one (`INSTANCE_REQUIRED`). |
| `--yes` | `-y` | Switch without asking. Required with `--json` or when stdin is not a terminal. |
| `--dir` | | Path to the project root directory. |
| `--json` | | Output structured facts envelope. |

- **What it shows:** the type, its replicas and what happens past the allowance as a key/value block, then the types it can switch to as a table with their price, rule and the command that switches. A switch ends with an `ok` line naming the new type and price.

```text
Type:                Essential (extra, $7.00/month)
Replicas:            up to 1
Past the allowance:  the app is paused until the 1st

Switch to  Price         Past the allowance                               Command
Elastic    $15.00/month  extra usage is billed and the app keeps running  kirak instance-type elastic
```

- **Only an extra switches.** The plan's included instance always has the plan's type: upgrade the plan instead, or deploy an extra instance of the type you want (`INCLUDED_INSTANCE`).
- **What a switch charges:** the days so far at the old price, the new price for the rest of the month. Switching to Essential charges the extra usage of the month so far at once, and an app already past a limit this month is paused within about 10 minutes. Switching to Scaling counts the whole month against the allowance.
- **The redeploy:** the command returns as soon as the switch is made. The app is redeployed with the new type's replicas in the background, which takes a few minutes; it waits while the app is paused.
- **Wallet short:** `WALLET_SHORT` with the missing amount and a top-up link for the owner; a developer of the owner's organization is told to ask the owner. Nothing is changed.
- **Other problems (exit code 1):** `SAME_TYPE`, `UNKNOWN_TYPE`, `CONFIRMATION_NEEDED` (no `--yes` with `--json` or without a terminal), `CANCELLED` (answered no; Ctrl+C at the question prints "Cancelled. Nothing was changed." and exits 130), Studio's refusal with its code and message (`DEPLOY_IN_PROGRESS` while a deploy runs, `NOT_DEPLOYED`, `INSTANCE_LIMIT`, `UNKNOWN_TYPE`, or `NOT_DEPLOYABLE` for a free app), `NO_PROJECT`, `NOT_LOGGED_IN`, `SESSION_EXPIRED` and `STUDIO_UNREACHABLE`. Requires `kirak login` or `KIRAK_API_KEY`: a claim token cannot switch a type.

---

### `kirak login` & `kirak logout`

Authenticates the CLI with Kirak Cloud:

```bash
# Browser sign-in: opens the browser, prints the URL and code (stderr), waits until approved
kirak login

# Same, with the result as the JSON envelope on stdout
kirak login --json

# Without blocking: start the login, print the URL and code, exit 0 ...
kirak login --no-wait
# ... then finish it: waits at most --timeout seconds (default 60); call again while it is pending
kirak login --wait

# Revoke the stored login in Studio and remove it from this machine
kirak logout
```

| Option | Description |
|---|---|
| `--no-wait` | Start the login, print the URL and code, keep the device code on this machine and exit 0 with `status: pending`. |
| `--wait` | Wait for the login `--no-wait` started, at most `--timeout` seconds. |
| `--timeout` | With `--wait`: how many seconds to wait for the approval (default 60). |
| `--json` | Write the facts envelope to stdout. |

The URL already carries the code; the user opens it and confirms. `kirak login` opens it in the browser and prints
it as a fallback; it opens no browser over SSH (`SSH_CONNECTION` or `SSH_TTY` set), on Linux without a display
(neither `DISPLAY` nor `WAYLAND_DISPLAY`), with `--json` or with `--no-wait`. It ends with
`ok     Logged in as EMAIL` on stdout (`data.email`; `Logged in` when Studio names no account), followed by
`Using KIRAK_API_KEY` when that variable is set. The email is stored beside the login, and a deploy refused with
`PROJECT_NOT_FOUND` names it. `kirak login` waits until the login is approved,
denied or expired (Studio's code lives 15 minutes). An agent or script whose commands may not block that long uses
`--no-wait`, shows the URL and code to the user, then runs `kirak login --wait` until it is done:

- **Pending:** `--no-wait`, and `--wait` before the approval, exit 0 with `data.status` `pending` (`user_code`,
  `verification_uri`, `expires_in` in seconds) and an `AUTHORIZATION_PENDING` warning whose `next` is
  `kirak login --wait`. As text, the URL and code are the result (`Open:` and `Code:` on stdout); the warning on
  stderr says the login waits and names `next` without repeating them (its `hint` has them in `--json`).
- **Done:** `--wait` exits 0 with `data.status` `authenticated` and stores the login.
- **Failed (exit 1):** `EXPIRED_TOKEN` (the code expired), `ACCESS_DENIED` (denied in the browser),
  `NO_PENDING_LOGIN` (`--wait` with no login started on this machine), `STUDIO_UNREACHABLE`, or Studio's own code
  uppercased (`INVALID_CLIENT`, `STUDIO_ERROR` for an answer without one). Each problem's `next` is the command to
  run: `kirak login --no-wait` to start over (`kirak login` after a blocking login), or `kirak login --wait` to try
  again. `--no-wait` with `--wait` is `bad_argument` (exit code 2).

The device code is kept beside the credentials file, owner-only like it, until the login is done, denied or expired.

`kirak logout` revokes the stored login in Studio, then removes it from this machine, and ends with `ok     Logged out`. A stored login from another Studio (`KIRAK_STUDIO_URL` names a different one) is kept, neither revoked nor removed. A login still waiting for approval, from `kirak login --no-wait` or a preview's claim link, is dropped too, so it cannot log this machine in again. The revoke is best effort: when Studio cannot be reached or refuses it, the login is still removed and the command reports a `REVOKE_FAILED` warning (a `warn` line; exit code 0). The Dev MCP `kirak_logout` tool does the same.

`KIRAK_API_KEY`, when set, is used instead of the stored login. `kirak login` and `kirak logout` then still store or remove (and revoke) the stored login, but report an `API_KEY_IN_USE` warning naming the variable: every command keeps using the key until it is unset.

The stored login belongs to the Studio URL it was issued for, and the CLI sends it only to that URL: after changing `KIRAK_STUDIO_URL`, run `kirak login` again. Studio URLs must use `https://`; `http://` is accepted only for `localhost` and `127.0.0.1`. `KIRAK_API_KEY` is not tied to a URL: it is sent to whatever `KIRAK_STUDIO_URL` names, so the same https rule applies. The credentials file is created owner-only (mode `0600`) on POSIX systems; on Windows it gets the ACL of the user profile. If the OS keyring is unavailable and the owner-only file cannot be created, `kirak login` fails rather than storing the token with looser permissions.

When the deploy service refuses the stored login token (expired or revoked), `kirak deploy`, `kirak env push`, `kirak logs`, `kirak instance-type` and `kirak db status --deployed` report `SESSION_EXPIRED` (exit code 1), with "Session expired. Run `kirak login` to re-authenticate." When the refused token came from `KIRAK_API_KEY`, the message says the key was refused instead: set a valid key, or unset it and run `kirak login`.
