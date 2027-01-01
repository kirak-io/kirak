<p align="center">
  <a href="https://kirak.io">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kirak-io/kirak/main/.github/assets/kirak-wordmark-white.svg">
      <img alt="Kirak" src="https://raw.githubusercontent.com/kirak-io/kirak/main/.github/assets/kirak-wordmark-black.svg" width="280">
    </picture>
  </a>
</p>

# Kirak

**Vibe-code the frontend. Declare the backend.**

The agent-first backend runtime for Python and FastAPI.

[![PyPI version](https://img.shields.io/pypi/v/kirak.svg)](https://pypi.org/project/kirak/)
[![Python Version](https://img.shields.io/pypi/pyversions/kirak.svg)](https://pypi.org/project/kirak/)
[![CI](https://github.com/kirak-io/kirak/actions/workflows/ci.yml/badge.svg)](https://github.com/kirak-io/kirak/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/kirak-io/kirak/blob/main/LICENSE.md)
[![Documentation](https://img.shields.io/badge/docs-kirak.io-blue.svg)](https://kirak.io/docs/)
[![Discord](https://img.shields.io/badge/Discord-join-5865F2.svg?logo=discord&logoColor=white)](https://discord.gg/49s5hkVTJu)

Kirak is an open-source FastAPI backend runtime, built for the agentic era. You or your coding agent declare the data model, access rules, and modules in a few JSON files, and Kirak serves the whole backend live: REST & GraphQL API, auth, row-level security, payments, storage and more.

**A problem shouldn't have to be solved twice.** That was true when people wrote every line, and it's still true now that agents write them. Auth, CRUD and access control have been rewritten in countless backends. In Kirak they're solved once, in the runtime, so there's no CRUD or auth code in your repo for you or your agent to maintain. Anything unique to your app is real Python you own, in hooks and custom routes.

```mermaid
flowchart LR
    subgraph Repo["Your repo"]
        direction TB
        subgraph Declare["Declare (JSON)"]
            direction TB
            M["models/*.json<br/>schema, access rules, indexes"]
            K["kirak.json<br/>database, modules, CORS"]
            A["agents/*.json · mcp/*.json<br/>AI agents and MCP tools"]
        end
        subgraph Code["Custom code (Python)"]
            P["src/*.py<br/>hooks and custom routes"]
        end
    end

    subgraph Runtime["Kirak runtime (FastAPI)"]
        direction TB
        API["REST & GraphQL API"]
        Auth["Auth: JWT, MFA, 200+ social providers"]
        RLS["Row- & column-level security"]
        Services["Payments · Storage · Notifications and more"]
        AI["AI agents · MCP servers"]
    end

    Clients["Web, mobile & MCP clients"]
    DB[("PostgreSQL · MySQL · SQLite")]

    Repo --> Runtime
    Clients <--> Runtime
    Runtime <--> DB
```

---

## Why Backend Boilerplate Trips Up Coding Agents

When coding agents (Claude Code, Grok Build, Codex, Copilot) build a backend on a traditional framework, they generate the plumbing too: ORM models, serializers, migrations, auth, and endpoint controllers. That's thousands of lines every project rewrites, and it causes four common problems:

1. **Context rot** — As generated code grows, the agent's context fills with plumbing instead of your product. Edits revert earlier fixes, signatures drift, and the agent guesses at dependencies.
2. **Missed access checks** — Agents tend to write the happy path. When authorization is hand-written on every route, an ownership check on `/api/posts/123` is easy to miss.
3. **Architectural drift** — Agents add code more readily than they refactor, so projects collect duplicate queries, mismatched migrations, and fragile schemas.
4. **The maintenance wall** — You end up owning thousands of lines of standard auth and CRUD code that nobody reviewed line by line, and debugging it when something fails under load.

### How Kirak Solves This

With Kirak, the boilerplate isn't generated code. **It's the runtime.**

- **Much less code** — For a mid-size SaaS backend, we estimate ~545 lines in a Kirak project versus ~19,600 generated, about 97% less. The whole backend fits in the agent's context.
- **Access rules in the runtime** — Rules are declared in each model, deny-by-default, and enforced by the runtime on every query.
- **Custom Python on the same rails** — Your hooks and custom routes use Kirak's own operations (for example `kirak.fetch`) as the current caller, so auth and row-level access rules apply automatically.

---

## Built for AI Coding Agents

Every Kirak project comes with tools that let a coding agent check its own work:

- **`AGENTS.md`** — `kirak new` writes an `AGENTS.md` with the project's CLI commands, conventions, and validation steps. `CLAUDE.md` and `GEMINI.md` import it, so Claude Code and Gemini CLI follow the same instructions.
- **JSON Schemas** — Every `kirak.json` and `models/*.json` points to a schema in `.kirak/`, so editors and agents can check each file as it's written.
- **`kirak validate`** — Run after each edit (`kirak validate --strict --code --json`) to catch invalid schema keys, broken references, secrets written into config, and hooks bound to events that don't exist, before the server starts.
- **`kirak catalog --json` and `kirak info`** — The agent reads the supported modules, database drivers, settings, and secrets from the installed runtime instead of guessing.
- **`kirak dev mcp`** — A local MCP server over stdio that lets the agent validate files, inspect schemas, check migrations, and read catalog facts. With monitoring on, it can also read recent requests and logs.
- **`GET /docs`** — The running API describes itself in one Markdown document, so a frontend agent can build against the real endpoints instead of guessing at schemas.

---

## The Mental Model

Define your model in a single declarative file (`models/posts.json`):

```json
{
  "table": "posts",
  "soft_delete": true,
  "indexes": [{"columns": ["user_id"]}],
  "schema": {
    "title":   {"type": "string", "required": true, "searchable": true},
    "body":    {"type": "text"},
    "user_id": {"type": "uuid", "required": true}
  },
  "access": {
    "fetch":   [{"role": "user"}],
    "search":  [{"role": "user"}],
    "create":  [{"role": "user", "condition": "user_id = {user_id}"}],
    "update":  [{"role": "user", "condition": "user_id = {user_id}"}],
    "delete":  [{"role": "user", "condition": "user_id = {user_id}"}],
    "restore": [{"role": "admin"}]
  }
}
```

Start the application with two lines of Python (`main.py`):

```python
from kirak import create_kirak_app

app = create_kirak_app(models_path="./models/")
```

That JSON file gives you:
- **Full CRUD API** — Paginated list (`fetch`), full-text search (`search`), detail lookup, create, partial update, soft-delete, and restore.
- **Row-Level Security (RLS)** — Evaluated on every query. New posts are stamped with the caller's `user_id`, users can only update or delete their own posts, and only admins can restore a deleted one.
- **Auto-Generated GraphQL** — A GraphQL endpoint with relational joins, aggregates (`count`, `sum`, `avg`, `min`, `max`), and `or:` filters.
- **Strict Validation** — Type casting, required fields, and bounds checking.
- **Schema Migrations** — A CLI migration engine for MySQL, PostgreSQL, and SQLite.
- **Soft-Delete Lifecycle** — Automatic `deleted_at` filtering, and restore (`PATCH /{model}/restore`). A model without soft delete removes rows for good with `DELETE /{model}/destroy`.
- **API Docs** — A Markdown `GET /docs` for AI coding agents and `GET /openapi.json` for OpenAPI clients.

The same file can also hide fields from output (`"hidden": true`) or make them read-only, so clients can't change values like `role` or `is_verified`.

---

## Always-On Auth & 200+ Social Providers

Authentication is built into the runtime, so you don't need an external auth service (Auth0, Clerk) or hand-written JWT logic:

- **Core authentication** — Email/password registration and login, email verification, password reset, rotating refresh tokens, and logout of one, all, or other sessions.
- **Social login** — 200+ OAuth2 providers, including Google, GitHub, Apple, Microsoft, Discord, and X. Declare the provider in `kirak.json` and put its secret in `.env`.
- **Native mobile sign-in** — Exchange an ID token from Apple or Google Sign-In (`POST /auth/{provider}/mobile`) without a browser redirect.
- **MFA and one-time codes** — TOTP authenticator apps (Google Authenticator, Authy, 1Password) on several devices, backup codes, passwordless sign-in by SMS or email code, and codes your own routes can ask for.
- **API keys** — Scoped keys for server-to-server calls, revocable at any time.
- **Brute-force defenses** — Rate limits per IP, email, and phone number, lockouts after repeated wrong codes, and dummy-hash timing so login doesn't reveal which emails exist.

---

## Beyond CRUD: Backend Modules You Switch On

A production backend needs more than tables. Instead of your agent writing SDK wrappers, webhook handlers, and worker queues, switch on modules in `kirak.json` (some need a pip extra, such as `kirak[ai]`):

- **Payments** — Checkout, subscriptions, disputes, and webhook signature verification for Stripe, Stripe Connect, Razorpay, Square, PayPal, Paddle, Paystack, Flutterwave, and 5 more gateways.
- **Storage** — Uploads, signed URLs, WebP compression, and thumbnails on local disk, AWS S3, Cloudflare R2, Google Cloud Storage, Azure Blob Storage, and 5 more.
- **Notifications** — Email (SES, SendGrid, and more), SMS (Twilio, SNS), push (FCM, APNs), chat (Slack, Discord, Telegram), signed outgoing webhooks, and an in-app inbox, with user notification preferences enforced.
- **Background Scheduler** — Delayed tasks, recurring cron jobs, and **Tick Mode** (`POST /_kirak/scheduler/tick`) for serverless hosts with no separate queue worker.
- **3rd-Party Integrations** — Connect user accounts to HubSpot, GitHub, Salesforce and 100+ more over OAuth2 or API keys, with automatic token refresh and an authenticated HTTP proxy.
- **AI Agents & MCP** — Declare agents (`agents/*.json`) and MCP servers (`mcp/*.json`) with streaming, cost caps, and human approval for sensitive actions.
- **Vector RAG** — Vector stores (Pinecone, S3 Vectors) and embeddings (OpenAI, Gemini, Ollama), available to agents as a tool.
- **Built-In Observability** — RED metrics, step-level request traces, slow request tracking, and AI token and USD spend, in the open-source runtime.

---

## Lifecycle Hooks

When you need custom business logic, write Python hooks in `src/hooks.py` and register them when the app starts. A `before_*` hook (sync or async) that raises stops the write, so the record is never saved. `after_*` hooks suit side effects like emails: if an async one fails, Kirak logs it and the request carries on.

A `kirak new` project already wires this up: `main.py` passes `register` from `src/__init__.py` as `on_kirak_ready`, and that calls `hooks.register(kirak)`.

```python
# src/hooks.py
from kirak.core.context import as_system
from kirak.core.exceptions import ValidationError

def register(kirak):
    @kirak.on("posts").hook("before_create")
    def validate_post(payload):
        if not payload["data"].get("title", "").strip():
            raise ValidationError("title can't be empty")
        return payload

    @kirak.on("orders").hook("after_create")
    async def send_confirmation(result):
        # A write returns ids, not the record: one id, or a list for a bulk create.
        ids = result["data"]["id"]
        orders = await kirak.fetch("orders", {"id__in": ids if isinstance(ids, list) else [ids]})
        for order in orders["data"]:
            # Sending email needs the system role; keep the block to this one call.
            with as_system():
                await kirak.notifications.send_email({
                    "to": order["customer_email"],
                    "subject": "Order confirmed",
                    "text_body": "Thank you for your order!",
                })
```

---

## Kirak vs. Supabase

| | Supabase | Kirak |
|---|---|---|
| **API layer** | PostgREST generates REST/GraphQL from your schema; you maintain the schema and migrations | REST & GraphQL served from JSON model files, with no CRUD code in your repo |
| **Access control** | Row-Level Security policies in SQL, enforced by Postgres | Access rules in JSON per model, enforced by the runtime on every query |
| **Custom logic** | Edge Functions in TypeScript on Deno, a separate runtime | Hooks and custom routes in Python/FastAPI, in the same runtime |
| **Database** | Postgres only | Postgres, MySQL, or SQLite |
| **Authentication** | Email, magic links, phone, 19 social providers plus custom OAuth/OIDC, MFA | 200+ social providers, TOTP MFA, SMS codes, API keys, native mobile sign-in |
| **Storage** | S3-compatible storage, image transformations on paid plans | Local disk or 9 object stores, with compression, thumbnails, and signed URLs |
| **Background jobs** | Supabase Cron and Queues, inside Postgres | Jobs, retries, and crons on your database, Redis, or RabbitMQ, plus serverless Tick Mode |
| **Payments** | Not built in; wire Stripe via Edge Functions | 12 gateways (Stripe, PayPal, Paddle, Razorpay, Square, and more), plus Stripe Connect |
| **Notifications** | Auth email templates; SMS only for phone login; no push or inbox | Email, SMS, push, Slack/Discord/Telegram, webhooks, and an in-app inbox |
| **Integrations** | No per-user connections; Wrappers query some external APIs from SQL | Users connect their own accounts (OAuth2 or API keys) with automatic token refresh; 112 profiles |
| **AI agents** | No agent runtime; call an LLM from an Edge Function | Agents in JSON, using your API as tools under the caller's access rules |
| **Vector & RAG** | pgvector; you write the embedding and retrieval code | Pinecone or S3 Vectors, with OpenAI, Gemini, or Ollama embeddings |
| **MCP** | An MCP server for managing your Supabase project | MCP servers for your own API, one JSON file each, under your access rules |
| **Monitoring** | Logs on every plan (1 day on Free, 7 on Pro) | Metrics, logs, traces, and AI run costs, in the open-source runtime |

*Comparison as of November 2026.*

---

## Quick Start

Requires Python 3.11+.

### 1. SQLite (the default; no database server needed)

```bash
pip install kirak
kirak new my-api
cd my-api
pip install .

kirak db makemigrations
kirak db migrate
kirak run
```

### 2. PostgreSQL or MySQL

```bash
pip install "kirak[postgres]"   # or "kirak[mysql]"
kirak new my-api --database postgres   # or --database mysql
cd my-api
pip install .

# Put the database user's password in .env as DB_PASSWORD

# Create the database (named my_api by default)
createdb my_api
# MySQL: also create the app user my_api_app that kirak new configured
# mysql -u root -p -e "CREATE DATABASE my_api; CREATE USER 'my_api_app'@'%' IDENTIFIED BY '...'; GRANT ALL PRIVILEGES ON my_api.* TO 'my_api_app'@'%';"

kirak db makemigrations
kirak db migrate
kirak run
```

Your API is live at `http://localhost:8000`:
- `GET /docs` — Markdown API docs for developers and AI agents.
- `GET /openapi.json` — An OpenAPI spec for tools like Swagger UI and Postman.

Full setup, including Windows commands: [Installation guide](https://kirak.io/docs/getting-started/installation/).

### 3. Put it online

```bash
kirak deploy
```

```text
ok     Your app is live.
       URL            https://<your-app>.kirak.dev
       Version        1
       Claim link     https://...
       Claim code     XXXX-XXXX
hint   Log in to keep it: kirak login
       .gitignore lists .kirak/deploy.json, this machine's deploy state: keep it out of git.
```

No account or email is needed. Kirak runs `kirak validate`, uploads the project with the secrets from your `.env`, and gives you a public URL on `kirak.dev`.

- **Claim it to keep it.** An unclaimed instance is temporary. Open the claim link, sign in, and enter the 8-character claim code: the result shows it in a terminal; elsewhere run `kirak deploy claim-code`.
- **Custom Python runs after the claim.** Until then, custom endpoints answer `403 INSTANCE_NOT_CLAIMED`, and hooks, tools and scheduled tasks don't run.
- **Redeploy to update.** Run `kirak deploy` again from the same folder to update the same instance. After claiming, `kirak login` lets you deploy from any machine.

You can also run the project anywhere Python runs. Unclaimed instance lifetime and free tier limits: [kirak.io/deploy](https://kirak.io/deploy).

---

## Documentation

Full documentation: **[kirak.io/docs](https://kirak.io/docs/)**.

| Guide | What it covers |
|---|---|
| [Installation](https://kirak.io/docs/getting-started/installation/) | Virtual environments, database driver extras, and project setup |
| [First API tutorial](https://kirak.io/docs/getting-started/tutorial/) | Models, migrations, auth, and business logic, step by step |
| [AI coding agents](https://kirak.io/docs/guides/ai-coding-agents/) | How agents read project facts, validate edits, and use the dev MCP server |
| [Defining models](https://kirak.io/docs/concepts/models/) | Field types, relations, indexes, soft delete, and schema rules |
| [Access control & RLS](https://kirak.io/docs/concepts/access-control/) | Roles, row-level conditions, tenant scoping, and column restrictions |
| [CRUD operations](https://kirak.io/docs/guides/crud-operations/) | Pagination, filters, slug routing, and internal models |
| [GraphQL](https://kirak.io/docs/guides/graphql/) | Relational queries, mutations, aggregates, and OR filters |
| [Lifecycle hooks](https://kirak.io/docs/concepts/hooks/) | Registering hooks, sync vs. async behavior, and system context |
| [Authentication](https://kirak.io/docs/authentication/core-auth/) | JWT auth, sessions, social login, OTP, and MFA |
| Modules | [Payments](https://kirak.io/docs/modules/payments/) · [Storage](https://kirak.io/docs/modules/storage/) · [Notifications](https://kirak.io/docs/modules/notifications/) · [Scheduler](https://kirak.io/docs/modules/scheduler/) · [Integrations](https://kirak.io/docs/modules/integrations/) · [AI agents](https://kirak.io/docs/modules/ai/) · [MCP](https://kirak.io/docs/modules/mcp/) · [Vector](https://kirak.io/docs/modules/vector/) |
| [Architecture](https://kirak.io/docs/concepts/architecture/) | The request pipeline, security layers, and database drivers |
| [Security hardening](https://kirak.io/docs/guides/security-hardening/) | Production checklist, timing defenses, and key rotation |
| [Performance tuning](https://kirak.io/docs/guides/performance/) | Connection pools, query optimization, and benchmarks |
| [CLI reference](https://kirak.io/docs/reference/cli/) | Every `kirak` command, from scaffolding to deploy |

---

## Examples

The [`examples/`](https://github.com/kirak-io/kirak/blob/main/examples/README.md) folder has 20 runnable, self-contained scripts. They use MySQL by default (`examples/kirak.json`), so you need a running MySQL server with a `kirak_examples` database.

```bash
cd examples
cp .env.example .env   # fill in DB_PASSWORD and the auth keys (see examples/README.md)
kirak db makemigrations
kirak db migrate
python quickstart.py
```

| File | What it shows |
|---|---|
| [`quickstart.py`](https://github.com/kirak-io/kirak/blob/main/examples/quickstart.py) | A minimal app with the full auto-generated CRUD API |
| [`with_hooks.py`](https://github.com/kirak-io/kirak/blob/main/examples/with_hooks.py) | Lifecycle hooks for validation and events |
| [`custom_routes.py`](https://github.com/kirak-io/kirak/blob/main/examples/custom_routes.py) | Custom routes that run as their caller |
| [`payments.py`](https://github.com/kirak-io/kirak/blob/main/examples/payments.py) | Payments with any configured gateway |
| [`ai.py`](https://github.com/kirak-io/kirak/blob/main/examples/ai.py) | AI generation, chat, and agents |
| [`vector_rag.py`](https://github.com/kirak-io/kirak/blob/main/examples/vector_rag.py) | An agent that answers from your documents (RAG) |
| [`monitoring.py`](https://github.com/kirak-io/kirak/blob/main/examples/monitoring.py) | RED metrics, request tracing, and OpenMetrics |
| [`custom_module.py`](https://github.com/kirak-io/kirak/blob/main/examples/custom_module.py) | Build and register your own Kirak module |

The [full list](https://github.com/kirak-io/kirak/blob/main/examples/README.md) also covers notifications, storage, the scheduler, multi-database setups, and custom payment, storage, email, chat, queue, and vector providers.

---

## Related Repositories

| Repository | What it is |
|---|---|
| [kirak-agent-kit](https://github.com/kirak-io/kirak-agent-kit) | Plugins that teach AI coding tools (Claude Code, Codex, GitHub Copilot and more) to build Kirak backends |
| [kirak-integration-profiles](https://github.com/kirak-io/kirak-integration-profiles) | The catalog of community integration profiles for the [Integrations module](https://kirak.io/docs/modules/integrations/) |

---

## Contributing

Contributions are welcome. The [Contributing Guide](https://github.com/kirak-io/kirak/blob/main/CONTRIBUTING.md) covers setup, tests, code style, and pull requests.

- **Bugs and feature requests:** open a [GitHub issue](https://github.com/kirak-io/kirak/issues). For anything bigger than a small fix, open an issue first so we can agree on the approach.
- **Questions and ideas:** use [GitHub Discussions](https://github.com/kirak-io/kirak/discussions).
- **Community chat:** join the [Kirak Discord](https://discord.gg/49s5hkVTJu).
- **Sign your commits:** every commit needs a DCO sign-off (`git commit -s`). A bot checks each pull request.
- **Security issues:** don't open a public issue. Report them privately as described in [SECURITY.md](https://github.com/kirak-io/kirak/blob/main/SECURITY.md).

By taking part, you agree to the [Code of Conduct](https://github.com/kirak-io/kirak/blob/main/CODE_OF_CONDUCT.md).

---

## License

Kirak is open-source software licensed under the [Apache License 2.0](https://github.com/kirak-io/kirak/blob/main/LICENSE.md). See [NOTICE](https://github.com/kirak-io/kirak/blob/main/NOTICE) and [THIRD-PARTY-LICENSES.md](https://github.com/kirak-io/kirak/blob/main/THIRD-PARTY-LICENSES.md) for third-party notices.
