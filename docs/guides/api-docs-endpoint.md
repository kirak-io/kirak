# API Documentation Endpoints

A deployed Kirak application automatically describes its HTTP API surface through two complementary endpoints:

| Endpoint | Target Audience | Format | Description |
|---|---|---|---|
| `GET /docs` | AI coding agents & human developers | Markdown | Single comprehensive Markdown document |
| `GET /openapi.json` | API clients, SDK generators, API gateways | OpenAPI 3.1 | Complete OpenAPI machine-readable schema |

Both endpoints are synthesized dynamically from the active runtime configuration and loaded models -- they reflect the exact models, fields, and access rules currently running.

> [!NOTE]
> Kirak does not serve heavy browser UI assets (Swagger UI / ReDoc) by default. For interactive testing, import `/openapi.json` into Postman, Insomnia, Bruno, or VS Code REST Client.

---

## What `/docs` Contains

The `/docs` Markdown document provides complete context for an AI coding agent or API caller:

1. **Quick Reference:** Base URLs, CRUD and GraphQL paths, authentication headers, active modules, and links to SDKs.
2. **Not Supported:** Clear boundaries on features Kirak does not support (e.g. whole-table updates without filters, GraphQL introspection).
3. **Authentication:** Exact token schemas, Bearer header requirements, refresh lifecycle, and session flows.
4. **Response Envelope:** Success and error envelope specifications with stable machine error codes.
5. **CRUD Operations:** Detailed endpoint tables per model, query filter syntax, pagination shapes, and model-specific request examples.
6. **Models:** Full field dictionary with types, constraints (`unique`, `searchable`, `read-only`), access rules, and field-level permissions.
7. **GraphQL:** Supported queries, relationship joins, aggregates, and multi-root atomic mutation specifications.
8. **Modules:** Configured module endpoints, active provider instances, and body parameters.
9. **MCP Servers:** Registered tools, schemas, and confirmation requirements.

> [!NOTE]
> Models marked `"internal": true` are completely excluded from `/docs` and `/openapi.json`.

---

## Filtered Documentation Views

Filter parameters allow clients and agents to request concise, targeted subsets of the full API surface:

* **Role-Scoped View:** `GET /docs?role=user` -- renders only the models, fields, and operations accessible to that role.
* **Model-Scoped View:** `GET /docs?models=posts,comments` -- isolates documentation to the specified models.
* **Combined Filters:** `GET /docs?role=user&models=posts`

Every response includes an `ETag` header; clients can pass `If-None-Match` to receive `304 Not Modified` when documentation has not changed.

---

## OpenAPI 3.1 Schema (`/openapi.json`)

The `/openapi.json` document replaces generic wildcard paths with concrete, model-specific route definitions (`/posts/fetch`, `/posts/create`), and attaches custom Kirak extension metadata:

| Extension | Target | Content |
|---|---|---|
| `x-kirak-access` | CRUD operations | Role permissions and row-level condition rules |
| `x-kirak-rate-limit` | Operations with rate limits | `max_requests`, `window_seconds`, and scope |
| `x-kirak-filter-operators` | Read endpoints & `/graphql` | Supported filter operator suffixes |
| `x-kirak-searchable` | Search operations | Array of searchable field names |
| `x-kirak-soft-delete` | Model tag | Indicates if soft delete is active |
| `x-kirak-relationship` | Foreign key properties | Name and key of the related model |
| `x-kirak-field-access` | Record schemas | Field-level read and write permission arrays |
| `x-kirak-effect` | Module routes that run an operation | `read`, `write` or `destructive` |

Each CRUD operation describes its `200` answer: the success envelope with what the operation returns as `data`. Where the answer depends on the request, the schema lists each shape under `anyOf`: `count` with or without `group_by`, and `create` and `update` with one record or a list. A filter parameter has the type of its field.

A module route that runs a catalog operation (such as `POST /auth/login`) also gets the operation's description, its params as the JSON request body, and, where the operation declares what it answers, a `200` response: the success envelope with that shape as `data`, with an example value on the main fields. Every module operation declares its answer, except those that answer a browser or another service (the webhooks, the integrations connect steps) and the HTML pages. A route that runs no operation declares its answer itself: the `admin`, `scheduler`, `notifications` inbox, preferences and `send-multi` routes and `GET /ai/agents` in the same envelope, the `monitoring` routes as the plain JSON they answer (`GET /monitoring/metrics` answers OpenMetrics text, so it has no JSON schema). The envelope's `pagination` is an object or `null`. A `payments` or `notifications` answer lists the keys every provider sends; a provider may add its own, such as the gateway's object. A route that answers with an HTML page or a redirect keeps its own response (`GET /auth/{provider}/login` is documented as `307`, the integrations connect and callback routes as `302`, or `303` for a form POST callback).

A module route serves every provider instance of its module, so its path stays a template (`/payments/webhook/{service}`, `/integrations/{name}/connect`). Where a path or query parameter, or a JSON or form body field, takes an instance name (the payments and storage `provider`, the integrations `{name}`), its schema has an `enum` of the instances configured in `kirak.json`, so a client or an LLM sees which names work. A param the route takes from its path is not repeated as a body field. MCP servers are not in `/openapi.json`: they speak MCP, not REST, and `/docs` lists them with their tools.

---

## TypeScript Types (`/types.ts`)

`GET /types.ts` answers the types [`kirak gen types`](../reference/cli.md#kirak-gen-types) writes, for a frontend that has the app's URL and not its project. They name what `/openapi.json` describes, so they follow the same `openapi.enabled` and `openapi.public` settings. `?register=false` is the command's `--no-register`.

---

## API Root

`GET /` answers that the API is up and where its documents are:

```json
{
  "statusCode": 200,
  "status": "success",
  "message": "The API is running. Read GET /docs for how to use it. Its exact schemas are in GET /openapi.json.",
  "data": {"status": "ok", "docs": "/docs", "openapi": "/openapi.json"}
}
```

A document that is turned off is `null`. The answer does not check the database, so it says only that the app is serving requests. A `/` route of your own (`@app.get("/")`) replaces it.

---

## Configuration Settings

Configure endpoint visibility in `kirak.json`:

```json
{
  "docs": {
    "enabled": true,
    "path": "/docs",
    "public": true
  },
  "openapi": {
    "enabled": true,
    "public": true
  }
}
```

* `docs.enabled: false` -- Disables the `/docs` route entirely (`404 NOT_FOUND`).
* `docs.public: false` -- Requires authentication to view `/docs` (`401 MISSING_TOKEN` for guests).
* `openapi.enabled: false` -- Disables `/openapi.json` and `/types.ts` (`404 NOT_FOUND`).
* `openapi.public: false` -- Requires authentication to view `/openapi.json` and `/types.ts`.

> [!SECURITY]
> For production deployments where the API structure should not be publicly discoverable, set both `docs.public` and `openapi.public` to `false` in `kirak.json`.

---

## Writing Well-Documented Custom Routes

Custom FastAPI routes mounted in Kirak automatically populate into `/docs` and `/openapi.json`:

```python
@app.get("/reports/monthly", summary="Monthly sales breakdown", tags=["Reports"])
async def monthly_report(month: str):
    """
    Generate aggregate sales figures per product category for the given month.
    
    - **month**: Format YYYY-MM
    """
    ...
```

* `summary`: Brief one-line description displayed in API tables.
* Docstring: Detailed documentation displayed in the route description block.
* `tags`: Groups the endpoint under the corresponding category heading.
* `include_in_schema=False`: Completely hides internal or debug endpoints from both documentation endpoints.
