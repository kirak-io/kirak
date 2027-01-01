# Installation & Quick Start

This guide takes you from zero to a running Kirak API in about five minutes. By the end, you will have a project with CRUD endpoints, JWT authentication, and a working database migration.

---

## Prerequisites

- **Python 3.11+** (tested on Python 3.11 through 3.15)
- **pip** (bundled with Python)
- A database of your choice:
    - **SQLite**: Built into Python, needs **no database server** (fastest way to get started).
    - **PostgreSQL 13+** or **MySQL 8.0.13+**: For client-server production databases.

---

## 1. Set Up a Virtual Environment

Always use an isolated virtual environment to prevent package conflicts and avoid `externally-managed-environment` errors on modern operating systems:

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

**Windows (PowerShell):**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

**Windows (Command Prompt):**
```cmd
python -m venv .venv
.venv\Scripts\activate.bat
```

---

## 2. Install Kirak

Kirak includes FastAPI, JWT authentication, GraphQL, and the CLI out of the box. Database drivers are optional extras so you only install what you need.

Run **one** of the following commands based on your chosen database:

**For SQLite (Zero setup / local file):**
```bash
pip install kirak
```

*— or —*

**For PostgreSQL (Production):**
```bash
pip install "kirak[postgres]"
```

*— or —*

**For MySQL (Production):**
```bash
pip install "kirak[mysql]"
```

*— or —*

**For All Database Drivers (CI / Testing):**
```bash
pip install "kirak[all-databases]"
```

Verify your installation:
```bash
kirak --help
```

> [!IMPORTANT]
> **Database Drivers Are Not Bundled by Plain `pip install kirak` (Except SQLite)**
> 
> Running a plain `pip install kirak` installs the core framework and CLI, but **does not bundle network database drivers**.
> - **SQLite** is the only database that works out of the box with plain `pip install kirak` (its driver is built into the Python standard library).
> - **For PostgreSQL or MySQL, you MUST explicitly install your preferred database driver.** If you run a plain `pip install kirak`, you must explicitly install the corresponding driver extra (`pip install "kirak[postgres]"` or `pip install "kirak[mysql]"`) before running migrations or connecting to your database. Otherwise, Kirak halts with `database_driver_not_installed`.

---

## 3. Create a New Project

The `kirak new` command scaffolds a complete project directory. Specify your target database engine with `--database` (SQLite when omitted):

**SQLite (the default):**
```bash
kirak new my-api
cd my-api
pip install .
```

**PostgreSQL:**
```bash
kirak new my-api --database postgres
cd my-api
pip install .
```

**MySQL:**
```bash
kirak new my-api --database mysql
cd my-api
pip install .
```

The scaffold creates the following structure:

```
my-api/
+-- main.py            # Application entry point
+-- kirak.json         # Project manifest (modules, database, CORS)
+-- .env               # Generated development secrets (gitignored); add DB_PASSWORD for a server database
+-- .env.example       # Template of secrets required by your manifest
+-- .gitignore
+-- .gitattributes     # Names the merge driver of migrations/models_snapshot.json
+-- pyproject.toml     # Project metadata
+-- AGENTS.md          # Guide for AI coding agents
+-- KIRAK.md           # Project doc for AI coding agents
+-- CLAUDE.md          # Imports AGENTS.md and KIRAK.md for Claude Code
+-- GEMINI.md          # Imports AGENTS.md and KIRAK.md for Gemini CLI
+-- .kirak/            # JSON Schemas for editor validation and autocompletion
+-- .vscode/
|   +-- settings.json  # VS Code schema mappings
+-- models/
|   +-- posts.json     # Starter data model (one model per JSON file)
+-- src/               # Your Python: hooks, agent tools, routes, tasks, providers
|   +-- __init__.py    # register(kirak), run by main.py once Kirak is ready
|   +-- hooks.py       # Lifecycle hooks for custom business logic
+-- migrations/        # Auto-generated SQL migrations
```

---

## 4. Understand the Project Manifest (kirak.json)

**`kirak.json`** is your application's control plane. It configures the runtime environment, enabled modules, network security, authentication behavior, and database connection settings.

Open `kirak.json` in your project root:

```json
{
  "$schema": "./.kirak/manifest.schema.json",
  "kirak_version": "1.1.2",
  "version": "1.0.0",
  "title": "my-api",
  "log_level": "INFO",
  "log_path": "logs",
  "hook_timeout_seconds": 5.0,
  "project_name": "my-api",
  "base_url": "http://localhost:8000",
  "modules": [],

  "database": {
    "type": "sqlite",
    "name": "my_api.db"
  },

  "cors": {
    "enabled": true,
    "allow_credentials": true,
    "allow_methods": ["*"],
    "allow_headers": ["*"],
    "origins": [
      "http://localhost:3000",
      "http://localhost:5173"
    ]
  },

  "auth": {
    "jwt_algorithm": "HS256",
    "access_token_expire_minutes": 15,
    "refresh_token_expire_days": 14,
    "cookie_name": "",
    "cookie_domain": "",
    "social_providers": []
  },

  "rate_limit": {
    "enabled": true,
    "default_max_requests": 100,
    "default_window_seconds": 60
  }
}
```

Your file also has starting settings for `notifications`, `storage`, `scheduler`, `monitoring`, `ai` and `payments`, left out here. They do nothing until you add the module's name to `modules`.

### What is Included in `kirak.json`?

| Section | Purpose | Common Customizations |
|---|---|---|
| **Root Metadata** | Application identity and logging | Change API `title`, `version`, `base_url`, `log_level`, or set `project_name` (shown in authenticator apps and SMS texts). |
| **`modules`** | Pluggable module activation | Opt into built-in features by listing them: `["storage", "notifications", "payments", "scheduler", "ai", "integrations", "vector", "mcp"]`. |
| **`database`** | Engine and connection pool settings | Switch between `sqlite`, `postgres`, or `mysql`; adjust `pool_min` and `pool_max` (passwords stay in `.env` as `DB_PASSWORD`). |
| **`cors`** | Cross-Origin Resource Sharing | Whitelist frontend client origins (Next.js, Vite, React, Vue, mobile apps) in `origins`, or match subdomains using `allow_origin_regex`. |
| **`auth`** | Token lifecycles and login features | Tune access token expiration (`access_token_expire_hours` or minutes), refresh token rotation, cookie settings, and enable social OAuth logins (`social_providers`). |
| **`rate_limit`** | Global API traffic throttling | Adjust default request quotas (e.g. 100 requests per 60s per IP) and declare `trusted_proxy_ips` for reverse proxies (Nginx, Cloudflare, AWS ALB). |

### What Can You Do With `kirak.json`?

1. **Activate Production Features Without Boilerplate:**
   Want cloud file storage, background jobs, or AI chat? Add `"storage"`, `"scheduler"`, or `"ai"` to `"modules": []`. Kirak automatically mounts their endpoints, runs required internal migrations, and exposes their Python SDK methods.
2. **Control Security & Access Centrally:**
   Keep all non-secret security rules in one place: CORS whitelists, rate-limit thresholds, and JWT expiration windows. No scattered middleware files to maintain.
3. **Customize URL Routes:**
   Add a `"routes"` block to prefix all CRUD endpoints (e.g. `"crud_prefix": "/api/v1"`), rebrand auth endpoints (`"auth_prefix": "/auth"`), or remap module paths (e.g. `"module_prefixes": {"payments": "/billing"}`).
4. **Environment Overrides with `kirak.local.json`:**
   `kirak.json` is committed to version control and shared across your team. For settings that differ on your local machine (such as a local database port or frontend test URL), create an optional `kirak.local.json` next to it. Kirak merges `kirak.local.json` over `kirak.json` at startup.

Validate your manifest anytime with:

```bash
kirak validate manifest
```

For the complete schema specification, see the [Configuration Reference](../reference/configuration.md).

---

## 5. Configure Environment Variables

Kirak enforces a strict separation between configuration and secrets:
- **Configuration** (table names, CORS origins, ports, rate limits) belongs in `kirak.json`.
- **Secrets** (passwords, JWT keys, encryption keys) belong in `.env`.

`kirak new` writes `.env` with generated development values for the required secrets, so the app starts with no edits:

```ini
# Signs access tokens (at least 32 bytes). Also the fallback of the other auth secrets.
KIRAK_AUTH_JWT_SECRET_KEY=<64 generated hex characters>

# Fernet key signing email verification and password reset links, and encrypting social sign-in codes.
KIRAK_AUTH_VERIFICATION_KEY=<a generated Fernet key>
```

With PostgreSQL or MySQL it also has an empty `DB_PASSWORD=`: put the database user's password there. `.gitignore` lists `.env`, so it is never committed. `.env.example` lists the same variables with no values, for whoever clones the project: they copy it to `.env` and fill it in.

Set your own secrets in production. To make a Fernet key:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Verify Secrets with `kirak env`

Run the built-in environment validator to confirm all required secrets are configured properly:

```bash
kirak env
```

`kirak env` checks your `.env` against the requirements declared in `kirak.json` and tells you whether any required secret is missing.

---

## 6. Understand the Generated Model

Open `models/posts.json`. Kirak scaffolds a starter `posts` model:

```json
{
  "$schema": "../.kirak/model.schema.json",
  "table": "posts",
  "soft_delete": true,
  "indexes": [{ "columns": ["user_id"] }],
  "schema": {
    "title":   { "type": "string",  "required": true, "searchable": true },
    "content": { "type": "text" },
    "user_id": { "type": "uuid", "required": true }
  },
  "access": {
    "fetch":   [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "search":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "count":   [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "exists":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "create":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "update":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "delete":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "restore": [{ "role": "admin" }]
  }
}
```

### The Mental Model:

Kirak is a declarative runtime, not a code generator. You describe your models and permissions in JSON, and Kirak mounts the entire API dynamically:

```mermaid
flowchart LR
    subgraph Repo["Your Repository"]
        M["models/*.json<br/>(Schema & Access)"]
        K["kirak.json<br/>(Config & Modules)"]
        H["src/*.py<br/>(Custom Logic)"]
    end

    subgraph Runtime["Kirak Engine (FastAPI)"]
        E["CRUD & GraphQL Engine"]
        A["Built-in Auth System"]
        R["Row-Level Security (RLS)"]
    end

    subgraph Output["Auto-Served API"]
        API["REST Endpoints<br/>(/fetch, /create, etc.)"]
        DOCS["GET /docs & /openapi.json"]
    end

    Repo --> Runtime
    Runtime --> Output
```

1. **Runtime-Managed Fields**: Never define `id`, `created_at`, `updated_at`, or `deleted_at`. Kirak automatically creates and maintains these columns on every table.
2. **Built-in Auth Tables**: `users`, `auth_tokens`, `auth_social`, and `auth_mfa` are managed by Kirak Core. You do not define them in `models/`.
3. **Data Schema vs. Access Policy**:
    - `"schema"` declares data types and constraints.
    - `"access"` declares granular role-based permissions and row-level security (RLS).
4. **Ownership Injection**: Notice `"condition": "user_id = {user_id}"` on `create`. Kirak automatically reads `user_id` from the caller's verified JWT and injects it into the insert statement, preventing callers from spoofing other users' IDs.

Validate your models anytime with:

```bash
kirak validate models
```

Until the next step writes the migration, it warns that the models have changes no migration covers yet.

---

## 7. Create the Database & Run Migrations

`kirak db makemigrations` writes the SQL that creates the tables and `kirak db migrate` runs it. On client-server databases the database itself must exist first:

- **SQLite**: No setup required. SQLite creates the database file automatically when the migration runs.
- **PostgreSQL**: Create the database named in `kirak.json` (`database.name`, default `my_api`):
  ```bash
  createdb my_api
  # Or in psql: CREATE DATABASE my_api;
  ```
- **MySQL**: Create the database named in `kirak.json` (`database.name`, default `my_api`):
  ```bash
  mysql -u root -p -e "CREATE DATABASE my_api CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
  ```
  `kirak new` writes the app user `my_api_app` into `database.user`. Create it with rights on that database only, and put its password in `.env` as `DB_PASSWORD`:
  ```bash
  mysql -u root -p -e "CREATE USER 'my_api_app'@'%' IDENTIFIED BY 'choose-a-password'; GRANT ALL PRIVILEGES ON my_api.* TO 'my_api_app'@'%';"
  ```

### Run the Initial Migration

```bash
kirak db makemigrations   # writes migrations/<time>_initial.sql and the models snapshot
kirak db migrate          # applies it
```

`kirak db migrate` prints:

```text
1 applied, 0 already applied.
```

The migration generates DDL sections for MySQL, PostgreSQL, and SQLite; Kirak automatically runs only the section matching your configured `database.type`.

---

## 8. Start the Server

The generated `main.py` is minimal:

```python
from dotenv import load_dotenv
load_dotenv()

from kirak import create_kirak_app

from src import register

app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register,
)
```

`register` (in `src/__init__.py`) registers the project's hooks, tools, routes and tasks once Kirak is ready.

Start the application with Uvicorn:

```bash
kirak run
```

The server starts on `http://localhost:8000` with hot-reload enabled.

---

## 9. Explore the API

### API Documentation

- **`http://localhost:8000/docs`**: Describes the running API in Markdown (tailored for AI coding agents and human inspection).
- **`http://localhost:8000/openapi.json`**: Standard OpenAPI 3.1 specification for API clients (Postman, Bruno, Insomnia).

---

### Step 1: Register a User

In a new terminal window, register a test user:

```bash
curl -X POST http://localhost:8000/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email": "alice@example.com", "password": "Secret!Pass123", "first_name": "Alice", "last_name": "Smith"}'
```

---

### Step 2: Verify the Account

> **Important — Check Your Server Terminal Log:**
> Kirak requires email verification before allowing a user to log in (`403 EMAIL_NOT_VERIFIED`). 
> 
> In a newly scaffolded project without a cloud notification provider enabled, Kirak automatically prints the verification link to the **terminal running Uvicorn**:
> 
> ```text
> [kirak] No verification email was sent for alice@example.com. Open this link to verify the account:
>   http://localhost:8000/auth/verify-email?token=...
> ```
> 
> **Copy and open that link in your browser**, then press **Verify my email** to mark Alice's account as verified before logging in.

---

### Step 3: Log In

Once verified, log in to obtain JWT access and refresh tokens:

```bash
curl -X POST http://localhost:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "alice@example.com", "password": "Secret!Pass123"}'
```

Response:

```json
{
  "statusCode": 200,
  "status": "success",
  "message": "Login successful",
  "data": {
    "user": { "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "alice@example.com", "role": "user" },
    "accessToken": "eyJhbGciOi...",
    "refreshToken": "eyJhbGciOi...",
    "expiresIn": 900
  }
}
```

---

### Step 4: Call CRUD Endpoints

Save the `accessToken` to an environment variable in your client terminal:

**macOS / Linux (Bash/Zsh):**
```bash
export TOKEN="your-access-token-here"
```

**Windows (PowerShell):**
```powershell
$TOKEN = "your-access-token-here"
```

**Windows (Command Prompt):**
```cmd
set TOKEN=your-access-token-here
```

#### Create a Post
Notice that you do **not** supply `user_id`; Kirak injects it from the JWT:

**macOS / Linux:**
```bash
curl -X POST http://localhost:8000/posts/create \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"data": {"title": "Hello Kirak", "content": "My first declared post"}}'
```

**Windows (PowerShell):**
```powershell
curl.exe -X POST "http://localhost:8000/posts/create" `
  -H "Authorization: Bearer $TOKEN" `
  -H "Content-Type: application/json" `
  -d '{"data": {"title": "Hello Kirak", "content": "My first declared post"}}'
```

#### Fetch Posts (Paginated & Filtered)

```bash
curl "http://localhost:8000/posts/fetch?limit=10&page=1" \
  -H "Authorization: Bearer $TOKEN"
```

#### Search Posts
Search across all fields marked `"searchable": true` with the `search` parameter:

```bash
curl "http://localhost:8000/posts/search?search=Kirak" \
  -H "Authorization: Bearer $TOKEN"
```

#### Update a Post (Row-Level Security Enforced)
A user can only update their own posts:

```bash
curl -X PUT http://localhost:8000/posts/update \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"where": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "data": {"title": "Updated Title"}}'
```

#### Soft Delete a Post
Sets `deleted_at`, making the record immediately invisible to all queries:

```bash
curl -X DELETE "http://localhost:8000/posts/delete?id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001" \
  -H "Authorization: Bearer $TOKEN"
```

---

## 10. Add Your First Hook

Hooks allow you to execute custom Python code before or after any CRUD or authentication event without modifying framework internals.

Open `src/hooks.py` and implement an `after_create` hook:

```python
def register(kirak):
    @kirak.on("posts").hook("after_create")
    async def after_post_created(result):
        # result contains the full response dict
        post_id = result["data"]["id"]
        print(f"[HOOK] Post {post_id} was successfully created!")
        return result  # Always return the result to continue the pipeline
```

`main.py` already runs it: it passes `register` from `src/__init__.py` as `on_kirak_ready`, and that calls `hooks.register(kirak)`. New modules (agent tools, routes, scheduler tasks) go next to `hooks.py` and are called from the same `register`.

Restart the server and create a post. You will see the hook output logged in your terminal.

---

## 11. Optional Modules

Kirak modules (Payments, Notifications, Storage, AI, Scheduler) are opt-in. Enable them by listing them in `kirak.json`:

```json
{
  "modules": ["storage", "payments", "notifications"]
}
```

Install the corresponding package extra for the providers you need. Common examples:

- **Local & S3 Storage**: `pip install "kirak[storage]"`
- **Square Payments**: `pip install "kirak[payments-square]"`
- **OpenAI Integration**: `pip install "kirak[ai-openai]"`

<details>
<summary><strong>Full Table of Optional Module Extras (33 Providers) — Click to Expand</strong></summary>

| Module / Provider | Install Command |
|---|---|
| **Notifications** (AWS SES Email) | `pip install "kirak[notifications-ses]"` |
| **Notifications** (AWS SNS SMS) | `pip install "kirak[notifications-sns]"` |
| **Notifications** (Twilio SMS) | `pip install "kirak[notifications-twilio]"` |
| **Notifications** (Apple APNs Push) | `pip install "kirak[notifications-apn]"` |
| **Notifications** (SendGrid, Mailgun, SMTP, FCM, Slack, Telegram) | *Built-in, no extra install required* |
| **Notifications** (All Providers Bundle) | `pip install "kirak[all-notifications]"` |
| **Payments** (Razorpay) | `pip install "kirak[payments-razorpay]"` |
| **Payments** (Square) | `pip install "kirak[payments-square]"` |
| **Payments** (Stripe, Stripe Connect, PayPal, Paddle, Paystack, Flutterwave, Mercado Pago) | *Built-in, no extra install required* |
| **Payments** (All Providers Bundle) | `pip install "kirak[all-payments]"` |
| **Storage** (Local, AWS S3, Cloudflare R2, DigitalOcean Spaces, Wasabi) | `pip install "kirak[storage]"` |
| **Storage** (Google Cloud Storage) | `pip install "kirak[storage-gcs]"` |
| **Storage** (Azure Blob Storage) | `pip install "kirak[storage-azure]"` |
| **Storage** (All Storage Providers) | `pip install "kirak[all-storage]"` |
| **AI** (OpenAI) | `pip install "kirak[ai-openai]"` |
| **AI** (Anthropic) | `pip install "kirak[ai-anthropic]"` |
| **AI** (Google Gemini) | `pip install "kirak[ai-google]"` |
| **AI** (All AI Providers) | `pip install "kirak[all-ai]"` |
| **AI** (MCP Servers as Agent Toolsets) | `pip install "kirak[ai-mcp]"` |
| **Vector** (Pinecone, OpenAI / Gemini Embeddings) | *Built-in, no extra install required* |
| **Vector** (Amazon S3 Vectors) | `pip install "kirak[vector-s3vectors]"` |
| **Vector** (All Vector Providers) | `pip install "kirak[all-vector]"` |
| **Scheduler** (Redis Queue) | `pip install "kirak[scheduler-redis]"` |
| **Scheduler** (RabbitMQ Queue) | `pip install "kirak[scheduler-rabbitmq]"` |
| **Scheduler** (All Queue Backends) | `pip install "kirak[all-scheduler]"` |
| **Monitoring** (RED Metrics) | `pip install "kirak[monitoring]"` |
| **Redis** (Rate Limiting, Session Blacklists, OTP) | `pip install "kirak[redis]"` |
| **MCP Module** (Serving MCP Tools) | `pip install "kirak[mcp]"` |
| **Everything Bundle** (All extras + both DB drivers) | `pip install "kirak[all]"` |

</details>

---

## 12. Put It Online

Kirak runs anywhere Python does. To share the API without setting up a server, `kirak deploy` puts the
project on Kirak's hosting in one command, with no account and no email:

```bash
kirak deploy
```

```text
ok     Your app is live.
       URL            https://<your-app>.kirak.dev
       Version        1
       Claim link     https://...
       Claim code     XXXX-XXXX
hint   Claim it to keep it: open the claim link, log in and enter the claim code. Claiming it also logs this computer in.
       .gitignore lists .kirak/deploy.json, this machine's deploy state: keep it out of git.
```

The deploy runs `kirak validate` first, sends the project's files (never `.env` or `kirak.local.json`) and
its secrets from `.env`, and prints the public URL. It also prints:

- **A claim link and code.** An unclaimed instance is temporary. Open the link, sign in, and enter the
  8-character claim code to make the instance yours and keep it running. Claiming it also logs this machine's CLI in.
  Hobby keeps it on Edge; Pro, Startup and Agency move it to their paid instance. One unclaimed preview per machine:
  claim it before `kirak deploy` makes another from a new folder. The result shows the code in a
  terminal; elsewhere (a pipe, CI) run `kirak deploy claim-code`. After five
  wrong codes the claim locks; `kirak deploy claim-code --new` makes a new code and unlocks it.
- **Custom Python**, when the project has Python files other than `main.py`: until the claim, custom endpoints answer `403 INSTANCE_NOT_CLAIMED`, and hooks, tools and tasks do not run. The output gives the file count.
- **When it expires**, while it is unclaimed, when the deployment service sends it.

Run `kirak deploy` again from the same folder to update the same instance: the CLI keeps its project id and
credentials in `.kirak/deploy.json` (never commit it; the CLI adds it to `.gitignore`). After claiming, deploy
with `kirak login`: that deploy writes `.kirak/project.json`, which you commit, and from then on any machine
logged in to your account deploys the same project.

How long an unclaimed instance lives, and what the free tier includes: [kirak.io/deploy](https://kirak.io/deploy).
Every option of the command: [kirak deploy](../reference/cli.md#kirak-deploy).

---

## What to Read Next

| Topic | Guide |
|---|---|
| Step-by-step tutorial building a custom Task Manager API | [First API Tutorial](tutorial.md) |
| Field types, relationships, indexes, and custom validation | [Defining Models](../concepts/models.md) |
| Filters, sorting, pagination, and bulk batch operations | [CRUD Operations](../guides/crud-operations.md) |
| Role-based access control and row-level ownership rules | [Access Control](../concepts/access-control.md) |
| Full lifecycle hooks for operations and authentication | [Hooks & Events](../concepts/hooks.md) |
| Configuration keys and environment variables | [Configuration Reference](../reference/configuration.md) |
