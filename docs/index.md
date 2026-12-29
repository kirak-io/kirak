# Kirak Documentation

**Model-driven CRUD engine and authentication runtime for FastAPI.**

Define your database schema in JSON. Kirak generates the REST API, handles database migrations, enforces role-based access control, and provides a complete auth system -- with zero boilerplate.

---

## What You Get

| Feature | Details |
|---|---|
| **CRUD API** | `fetch`, `search`, `count`, `exists`, `create`, `update`, `upsert`, `delete`, `destroy`, `restore` routes auto-generated for every model |
| **Authentication** | JWT login/register, refresh tokens, email verification, password reset, API keys |
| **Social Auth** | Social login with 200+ providers ([Google, GitHub, Apple, ...](reference/social-providers.md)), web + mobile |
| **OTP & MFA** | Sign-in by SMS or email code, email verification by code, TOTP multi-factor authentication, backup recovery codes |
| **Role-Based Access** | Per-operation access rules with per-row ownership conditions and field-level permissions |
| **Soft Delete** | `deleted_at`-based soft delete with hard destroy; auto-managed |
| **Hooks** | Before/after hooks on every CRUD operation and auth event |
| **Migrations** | Multi-dialect CLI-driven schema migrations for MySQL, PostgreSQL, and SQLite |
| **GraphQL** | Auto-generated GraphQL endpoint for joins, aggregates, and multi-root atomic mutations |
| **MCP** | Model Context Protocol servers for AI coding agents (`mcp/*.json`) |
| **Optional Modules** | Notifications, Payments, Integrations, Storage, Scheduler, AI, Vector, MCP, Monitoring -- lazy-loaded |

---

## Quick Start

```bash
pip install 'kirak[postgres]'          # or [mysql]; plain kirak for SQLite
kirak new my-api --database postgres  # or mysql; without --database, SQLite
cd my-api
pip install .                         # the project's dependencies, driver included
# .env has generated development secrets; add the database password as DB_PASSWORD
createdb my_api                       # MySQL: CREATE DATABASE my_api; SQLite: nothing to do
kirak db makemigrations
kirak db migrate
kirak run
```

Your API is live at `http://localhost:8000`. `GET /docs` describes it in Markdown and `GET /openapi.json` as an OpenAPI 3.1 document.

To put it online, run `kirak deploy` from the project folder: it prints a public URL on Kirak's hosting, with no account or email needed, and a claim link. Claim the instance to keep it running ([Put It Online](getting-started/installation.md#12-put-it-online); free tier terms at [kirak.io/deploy](https://kirak.io/deploy)).

---

## Documentation Sections

### Getting Started

| Document | Description |
|---|---|
| [Installation & Quick Start](getting-started/installation.md) | Install, create a project, run your first API |
| [First API Tutorial](getting-started/tutorial.md) | End-to-end walkthrough: model, migration, API, hooks |

### Concepts

| Document | Description |
|---|---|
| [Architecture](concepts/architecture.md) | Request lifecycle, runtime engine, and internal design |
| [Defining Models](concepts/models.md) | Field types, schema options, soft delete, relationships |
| [Access Control](concepts/access-control.md) | RBAC, row-level security grammar, tenant scoping, field-level access |
| [Hooks & Events](concepts/hooks.md) | Before/after hooks for CRUD and auth events |
| [Response Envelope](concepts/response-envelope.md) | The shared success/error response contract |
| [Observability](concepts/observability.md) | Built-in RED metrics, request tracing, log capture, alerting |

### Guides

| Document | Description |
|---|---|
| [CRUD Operations](guides/crud-operations.md) | Filters, pagination, ordering, bulk operations |
| [GraphQL](guides/graphql.md) | The auto-generated GraphQL endpoint: joins, aggregates, atomic mutations |
| [Common Patterns](guides/common-patterns.md) | Cookbook of recurring access-control and data patterns |
| [Testing](guides/testing.md) | Unit and integration testing Kirak applications |
| [Security Hardening](guides/security-hardening.md) | Production security checklist and invariants |
| [Performance](guides/performance.md) | Connection pool tuning and scaling guidance |
| [Troubleshooting](guides/troubleshooting.md) | Common errors and how to resolve them |
| [AI Coding Agents](guides/ai-coding-agents.md) | How coding agents get facts from the CLI and validate edits |
| [API Docs Endpoint](guides/api-docs-endpoint.md) | `/docs` Markdown rendering and `/openapi.json` schemas |
| [Building a Provider Profile](guides/building-a-provider-profile.md) | Authoring declarative SaaS integration profiles |

### Authentication

| Document | Description |
|---|---|
| [Core Auth](authentication/core-auth.md) | JWT login/register, refresh tokens, email verification, API keys |
| [Social Auth](authentication/social-auth.md) | Social login with 200+ providers (Google, GitHub, Apple, ...) |
| [MFA & OTP](authentication/mfa-otp.md) | One-time codes by SMS and email, and TOTP multi-factor authentication |
| [Standalone Auth](authentication/standalone-auth.md) | Running Kirak as a standalone auth microservice |

### Modules

| Document | Description |
|---|---|
| [Notifications](modules/notifications.md) | Email, SMS, push, chat, and webhooks, plus an in-app inbox |
| [Payments](modules/payments.md) | Stripe, Razorpay, Square, PayPal, Paddle, Paystack, Flutterwave, Mercado Pago, Xendit, Airwallex, Omise, Telr |
| [Integrations](modules/integrations.md) | Connect OAuth 2 accounts or save API keys; token refresh and proxy routing |
| [Storage](modules/storage.md) | File and image upload: local disk, S3, Wasabi, R2, Spaces, Cubbit, OVHcloud, B2, GCS, Azure Blob |
| [Scheduler](modules/scheduler.md) | Background tasks and recurring cron jobs: Database, Redis, and RabbitMQ backends |
| [AI Integration](modules/ai.md) | Prompts, structured output, and agents on OpenAI, Anthropic, or Gemini |
| [Vector](modules/vector.md) | Embeddings and vector search for RAG: Pinecone or S3 Vectors |
| [MCP Servers](modules/mcp.md) | Model Context Protocol servers for AI coding agents (`mcp/*.json`) |

### Reference

| Document | Description |
|---|---|
| [CLI Reference](reference/cli.md) | `kirak new`, facts, validation, and `kirak db` migration commands |
| [Configuration](reference/configuration.md) | All environment variables and `kirak.json` options |
| [HTTP API Reference](reference/http-api.md) | Every route, request/response shape, and filter operator |
| [Database Layer](reference/database.md) | Connection pooling, dialect differences, and migration files |
| [Middleware](reference/middleware.md) | Request context, security headers, and ASGI middleware stack |
| [Redis Integration](reference/redis.md) | Sliding-window rate limiting, query caching, OTP, and queues |
| [Rate Limiting](reference/rate-limiting.md) | Per-model and global rate limit configuration |
| [Monitoring](reference/monitoring.md) | Prometheus metrics, health checks, and traces |
| [Problem Codes](reference/problem-codes.md) | Stable error codes reported by `kirak validate` |
| [Social Providers](reference/social-providers.md) | Complete directory of supported social login providers |
| [Integration Profiles](reference/integration-profiles.md) | Complete schema specification for integration profiles |

### Contributing

| Document | Description |
|---|---|
| [Contributing Guide](contributing/index.md) | Overview of developer workflows and contributing rules |
| [Adding a Provider](contributing/adding-a-provider.md) | Adding a third-party payment, notification, or storage provider |
| [Adding a Module](contributing/adding-a-module.md) | Adding a built-in module to Kirak core |
| [Building Custom Modules](contributing/building-modules.md) | Developing application-level modules on `BaseModule` |
| [Changing a Config Schema](contributing/changing-a-schema.md) | Modifying JSON Schema definitions and dataclasses |
| [Changelog](contributing/changelog.md) | Release history, migration notes, and breaking changes |

---

## License

Apache License 2.0 -- see [LICENSE.md](https://github.com/kirak-io/kirak/blob/main/LICENSE.md).
