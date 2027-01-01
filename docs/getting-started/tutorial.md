# Build Your First API

This tutorial walks you through building a complete, production-ready backend with Kirak. By the end, you will understand the core mental model and have a running API with authentication, data validation, row-level security, and schema migrations.

The application we will build is a **Task Manager API** where authenticated users create, view, search, and update their own tasks, while administrators have full oversight.

---

## Prerequisites

- **Python 3.11+** (tested on 3.11 through 3.15)
- **pip**
- A database:
    - **SQLite** (built-in, no server required; recommended for following this tutorial)
    - **PostgreSQL 13+** or **MySQL 8.0.13+**

---

## 1. Set Up a Virtual Environment & Install Kirak

Always use an isolated virtual environment:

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

Install Kirak with the driver matching your database:

**SQLite:**
```bash
pip install kirak
```

**PostgreSQL:**
```bash
pip install "kirak[postgres]"
```

**MySQL:**
```bash
pip install "kirak[mysql]"
```

Verify the installation:
```bash
kirak --help
```

---

## 2. Create a New Project

Scaffold a new project using `kirak new`. Use the `--database` flag to pre-configure your database engine (SQLite when omitted):

**SQLite (the default):**
```bash
kirak new task-api
cd task-api
pip install .
```

**PostgreSQL:**
```bash
kirak new task-api --database postgres
cd task-api
pip install .
```

**MySQL:**
```bash
kirak new task-api --database mysql
cd task-api
pip install .
```

You now have a clean project structure:

```
task-api/
+-- main.py              # Application entry point
+-- kirak.json           # Manifest: database connection, CORS, rate limits
+-- .env                 # Generated development secrets (gitignored)
+-- .env.example         # Template of required secrets
+-- pyproject.toml
+-- models/
|   +-- posts.json       # Sample model (we will replace this)
+-- src/
|   +-- __init__.py      # register(kirak), run by main.py once Kirak is ready
|   +-- hooks.py         # Custom Python business logic
+-- migrations/          # Auto-generated SQL migrations
```

---

## 3. Configure Environment Variables

`kirak new` already wrote `.env` with generated development values for the required secrets (`KIRAK_AUTH_JWT_SECRET_KEY` and `KIRAK_AUTH_VERIFICATION_KEY`), so with SQLite there is nothing to set. With PostgreSQL or MySQL, put the database user's password in `.env`:

```ini
DB_PASSWORD=your-database-password
```

`.env` is gitignored. Set your own secrets in production; `.env.example` lists the variables with no values.

> **Note (Database Settings in `kirak.json`):**
> Because `kirak new` set the database engine (`--database`, SQLite by default), `kirak.json` already has the correct database engine and port configured. 
> 
> If you are using PostgreSQL or MySQL, check the `"database"` block in `kirak.json` to verify the host (`"localhost"`), database name (`"task_api"`), and username (`"postgres"` for PostgreSQL, `"task_api_app"` for MySQL). For SQLite, no database settings need to be modified.

### Check Secrets with `kirak env`

Confirm that all required environment variables are set:

```bash
kirak env
```

---

## 4. Understand the Mental Model

Before defining our model, understand what Kirak handles automatically:

### 1. Runtime-Managed Fields
Kirak automatically creates, populates, and manages these four columns on every model. **Never add them to your JSON schema**:

| Field | Type | When Managed |
|---|---|---|
| `id` | `UUID` (`CHAR(36)` on MySQL and SQLite) | UUIDv7 primary key Kirak sets on `INSERT`. |
| `created_at` | `TIMESTAMP` | UTC timestamp recorded on `INSERT`. |
| `updated_at` | `TIMESTAMP` | UTC timestamp updated on every `UPDATE`. |
| `deleted_at` | `TIMESTAMP` | UTC timestamp set on soft `delete`, cleared on `restore`. |

### 2. Built-In Auth Tables
Kirak Core manages all authentication tables automatically (`users`, `auth_tokens`, `auth_social`, `auth_mfa`, and `auth_codes`). They are automatically generated in migrations — you do not define them.

### 3. Clear Separation: Schema vs. Access
Every model JSON separates what the data looks like from who is allowed to touch it:

```
model.json
├── schema     -> Defines columns, data types, constraints, and defaults
└── access     -> Defines permissions, row-level security (RLS), and ownership rules
```

### 4. The Request & Security Pipeline
When an API request arrives, it flows through Kirak's security pipeline automatically. No CRUD endpoints or permission checks need to be manually coded:

```mermaid
flowchart TD
    Req["Incoming HTTP Request<br/>(e.g., POST /tasks/create)"] --> Auth["1. Auth & JWT Verification<br/>(Extracts user_id, role)"]
    Auth --> Access["2. Access Policy Engine<br/>(Verifies role has 'create' permission)"]
    Access --> Inject["3. Claim Injection & RLS<br/>(Auto-injects user_id from token)"]
    Inject --> BeforeHook["4. Before Hook (Optional)<br/>(Validation or mutation)"]
    BeforeHook --> DB[("5. Database Execution<br/>(Parameterized SQL)")]
    DB --> AfterHook["6. After Hook (Optional)<br/>(Side-effects, background jobs)"]
    AfterHook --> Resp["7. Response Envelope<br/>({statusCode, status, message, data})"]
```

---

## 5. Define the Tasks Model

Delete the starter `models/posts.json` file and create `models/tasks.json`:

```json
{
  "$schema": "../.kirak/model.schema.json",
  "table": "tasks",
  "soft_delete": true,
  "indexes": [{ "columns": ["user_id"] }],
  "schema": {
    "title":       { "type": "string",  "required": true, "max_length": 200, "searchable": true },
    "description": { "type": "text" },
    "status":      { "type": "string",  "required": true, "default": "pending",
                     "enum": ["pending", "in_progress", "done"] },
    "user_id":     { "type": "uuid", "required": true }
  },
  "access": {
    "fetch":   [{ "role": "user",  "condition": "user_id = {user_id}" },
                { "role": "admin" }],
    "search":  [{ "role": "user",  "condition": "user_id = {user_id}" },
                { "role": "admin" }],
    "count":   [{ "role": "user",  "condition": "user_id = {user_id}" },
                { "role": "admin" }],
    "create":  [{ "role": "user",  "condition": "user_id = {user_id}" },
                { "role": "admin" }],
    "update":  [{ "role": "user",  "condition": "user_id = {user_id}" },
                { "role": "admin" }],
    "delete":  [{ "role": "user",  "condition": "user_id = {user_id}" },
                { "role": "admin" }],
    "restore": [{ "role": "admin" }]
  }
}
```

### Key Highlights of this Model:
- **`soft_delete: true`**: When a record is deleted, Kirak sets `deleted_at` instead of dropping the row. Soft-deleted tasks are invisible to `fetch`, `search`, and `count` queries.
- **`indexes`**: Every model needs at least one. This one keeps a user's own tasks fast to find.
- **`enum` on `status`**: Enforces validation at the API boundary. Submitting any value other than `"pending"`, `"in_progress"`, or `"done"` returns an immediate `400 VALIDATION_ERROR`.
- **`searchable: true` on `title`**: Enables text search via `GET /tasks/search`.
- **Deny-by-default Access**: If an operation or role is not explicitly listed in `"access"`, requests are rejected with `403 PERMISSION_DENIED`. Notice that only the `admin` role can `restore` a deleted task.
- **Row-Level Security (`condition`)**: Kirak appends an SQL `WHERE user_id = <token_user_id>` clause automatically. Regular users only ever see and modify their own tasks.
- **Automatic Ownership Injection**: On `create`, Kirak extracts `user_id` from the caller's JWT claims and injects it into the `INSERT`. Clients cannot forge another user's ID.

### Validate Your Model
Check your schema for errors before generating SQL:

```bash
kirak validate models
```

It warns that the models have changes no migration covers yet. The next step writes that migration.

---

## 6. Run the Initial Migration

- **SQLite**: No database creation step needed. SQLite creates the database file automatically.
- **PostgreSQL**: Ensure the database exists (matching `"name"` in `kirak.json`):
  ```bash
  createdb task_api
  ```
- **MySQL**: Ensure the database exists (matching `"name"` in `kirak.json`):
  ```bash
  mysql -u root -p -e "CREATE DATABASE task_api CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
  ```
  Then create the app user `task_api_app` with rights on that database only, and put its password in `.env` as `DB_PASSWORD`:
  ```bash
  mysql -u root -p -e "CREATE USER 'task_api_app'@'%' IDENTIFIED BY 'choose-a-password'; GRANT ALL PRIVILEGES ON task_api.* TO 'task_api_app'@'%';"
  ```

Generate and apply the initial database migration:

```bash
kirak db makemigrations   # writes migrations/<time>_initial.sql and the models snapshot
kirak db migrate          # applies it
```

`kirak db migrate` prints:

```text
1 applied, 0 already applied.
```

Your database now contains the `tasks` table as well as all auth tables (`users`, `auth_tokens`, etc.).

---

## 7. Start the Server

Start your API with Uvicorn:

```bash
kirak run
```

Your API is live at `http://localhost:8000`. You can inspect the markdown API documentation at `http://localhost:8000/docs`.

---

## 8. Test Your API

### Step 1: Register a User

In a separate terminal window, register a user:

```bash
curl -X POST http://localhost:8000/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email": "alice@example.com", "password": "Secret!Pass123", "first_name": "Alice"}'
```

---

### Step 2: Verify the Account

> **Important — Check Your Server Terminal Log:**
> Until a production email provider is configured, Kirak prints the email verification link directly to the **terminal running Uvicorn**:
> 
> ```text
> [kirak] No verification email was sent for alice@example.com. Open this link to verify the account:
>   http://localhost:8000/auth/verify-email?token=...
> ```
> 
> **Copy and open that link in your web browser**, then press **Verify my email** to verify Alice's account before attempting to log in.

---

### Step 3: Log In

Log in to receive your JWT access token:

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

### Step 4: Work with Tasks

Store your access token in an environment variable:

**macOS / Linux (Bash/Zsh):**
```bash
export TOKEN="eyJhbGciOi..."
```

**Windows (PowerShell):**
```powershell
$TOKEN = "eyJhbGciOi..."
```

**Windows (Command Prompt):**
```cmd
set TOKEN=eyJhbGciOi...
```

#### Create a Task
Note that `user_id` is automatically injected from the token:

```bash
curl -X POST http://localhost:8000/tasks/create \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"data": {"title": "Write documentation", "status": "in_progress"}}'
```

Response:
```json
{
  "statusCode": 200,
  "status": "success",
  "message": "tasks created successfully",
  "data": { "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001" }
}
```

#### Fetch Tasks
Only tasks belonging to the current user are returned:

```bash
curl "http://localhost:8000/tasks/fetch?limit=10&page=1" \
  -H "Authorization: Bearer $TOKEN"
```

#### Search Tasks
Pass the text as `search`:

```bash
curl "http://localhost:8000/tasks/search?search=documentation" \
  -H "Authorization: Bearer $TOKEN"
```

#### Update a Task
Row-level security ensures users cannot modify tasks belonging to others:

```bash
curl -X PUT http://localhost:8000/tasks/update \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"where": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, "data": {"status": "done"}}'
```

#### Soft-Delete a Task
Marks the task as deleted (`deleted_at` set):

```bash
curl -X DELETE "http://localhost:8000/tasks/delete?id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001" \
  -H "Authorization: Bearer $TOKEN"
```

---

## 9. Add Business Logic with Hooks

Hooks run before or after database operations without modifying generated routes.

Open `src/hooks.py` and register an `after_create` hook:

```python
def register(kirak):
    @kirak.on("tasks").hook("after_create")
    async def log_new_task(result):
        task_id = result["data"]["id"]
        print(f"[HOOK] Task #{task_id} was created. Trigger notifications or async jobs here.")
        return result  # Always return the result to continue the pipeline
```

There is nothing to add to `main.py`: it passes `register` from `src/__init__.py` as `on_kirak_ready`, and that calls `hooks.register(kirak)`.

Restart Uvicorn and create a task via curl. The log message will display in your server terminal.

---

## 10. Evolve Your Model

As requirements change, you update the JSON model and generate incremental migrations.

Add a `priority` field to `models/tasks.json`:

```json
"priority": { "type": "integer", "default": 0 }
```

Generate and apply the migration:

```bash
kirak db makemigrations add-priority-field
kirak db migrate
```

Kirak updates your database schema while preserving existing data, populating existing rows with the default value `0`.

---

## 11. Put It Online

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
warn   Custom Python is off in the preview; claim it to turn it on (1 file).
       Until then, custom endpoints answer 403 INSTANCE_NOT_CLAIMED, and hooks, tools and tasks don't run.
```

The deploy runs `kirak validate` first, sends the project's files (never `.env` or `kirak.local.json`) and
its secrets from `.env`, and prints the public URL. It also prints:

- **A claim link and code.** An unclaimed instance is temporary. Open the link, sign in, and enter the
  8-character claim code to make the instance yours and keep it running. Claiming it also logs this machine's CLI in.
  Hobby keeps it on Edge; Pro, Startup and Agency move it to their paid instance. One unclaimed preview per machine:
  claim it before `kirak deploy` makes another from a new folder. The result shows the code in a
  terminal; elsewhere (a pipe, CI) run `kirak deploy claim-code`. After five
  wrong codes the claim locks; `kirak deploy claim-code --new` makes a new code and unlocks it.
- **When it expires**, while it is unclaimed, when the deployment service sends it.

Run `kirak deploy` again from the same folder to update the same instance: the CLI keeps its project id and
credentials in `.kirak/deploy.json` (never commit it; the CLI adds it to `.gitignore`). After claiming, deploy
with `kirak login`: that deploy writes `.kirak/project.json`, which you commit, and from then on any machine
logged in to your account deploys the same project.

How long an unclaimed instance lives, and what the free tier includes: [kirak.io/deploy](https://kirak.io/deploy).
Every option of the command: [kirak deploy](../reference/cli.md#kirak-deploy).

---

## 12. What to Read Next

You have experienced the complete Kirak development cycle: declare schema -> migrate -> secure -> extend with hooks -> evolve.

```mermaid
flowchart LR
    A["1. Declare<br/>(models/*.json)"] --> B["2. Validate<br/>(kirak validate)"]
    B --> C["3. Migrate<br/>(kirak db makemigrations)"]
    C --> D["4. Extend<br/>(src/*.py)"]
    D --> E["5. Evolve<br/>(Repeat as schema changes)"]
```

| Topic | Guide |
|---|---|
| Complete field types, validations, and indexes | [Defining Models](../concepts/models.md) |
| Filtering, pagination, sorting, and bulk CRUD operations | [CRUD Operations](../guides/crud-operations.md) |
| Advanced access control, guest access, and dynamic conditions | [Access Control](../concepts/access-control.md) |
| Sync vs. async hooks, before/after interceptors, and auth hooks | [Hooks & Events](../concepts/hooks.md) |
| Social login, Multi-Factor Authentication (TOTP), and sign-in codes by SMS or email | [Authentication Guide](../authentication/core-auth.md) |
| Optional modules | [Storage](../modules/storage.md), [Payments](../modules/payments.md), [Notifications](../modules/notifications.md), [AI](../modules/ai.md), [Scheduler](../modules/scheduler.md) |
