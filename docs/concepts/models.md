# Defining Models

Models are the core declaration in Kirak. Every model is a JSON document that defines a database table, its field types, validation constraints, security rules, indexes, and runtime behavior.

---

## Model Anatomy

Every model JSON document separates data structure from security policy:

```mermaid
flowchart TD
    Model["models/<name>.json"] --> Top["Top-Level Settings<br/>(table, soft_delete, id_type, max_limit, slug, tenant)"]
    Model --> Schema["schema Block<br/>(Field types, constraints, defaults, search)"]
    Model --> Access["access Block<br/>(Role permissions, row-level security RLS)"]
    Model --> Extras["Indexes & Caching<br/>(indexes, rate_limit, cache)"]

    subgraph AutoFields["Auto-Managed by Runtime (Never declare in schema)"]
        F1["id (UUID or Integer Primary Key)"]
        F2["created_at (UTC Timestamp on INSERT)"]
        F3["updated_at (UTC Timestamp on UPDATE)"]
        F4["deleted_at (Managed on Soft-Delete)"]
    end
```

---

## File Layout Options

You can organize your models in one of two formats:

### 1. Directory Layout (Recommended)
Pass `models_path="./models/"`. Each file in the directory defines one model, named by its filename:

```text
models/
├── posts.json       # Defines the "posts" model
├── products.json    # Defines the "products" model
└── orders.json      # Defines the "orders" model
```

`models/posts.json`:
```json
{
  "$schema": "../.kirak/model.schema.json",
  "table": "posts",
  "soft_delete": true,
  "indexes": [{ "columns": ["user_id"] }],
  "schema": {
    "title":   { "type": "string", "required": true, "max_length": 200, "searchable": true },
    "content": { "type": "text" },
    "user_id": { "type": "uuid", "required": true }
  },
  "access": {
    "fetch":  [{ "role": "*" }],
    "create": [{ "role": "user", "condition": "user_id = {user_id}" }],
    "update": [{ "role": "user", "condition": "user_id = {user_id}" }]
  }
}
```

### 2. Single-File Layout
Pass `models_path="./models.json"`. One JSON file maps model names to their configurations:

```json
{
  "posts": {
    "table": "posts",
    "schema": { ... },
    "access": { ... }
  },
  "orders": {
    "table": "orders",
    "schema": { ... },
    "access": { ... }
  }
}
```

---

## Reserved Fields

Kirak automatically creates, populates, and indexes these four columns. **Do not include them in your `schema` block**:

| Field | Type | Managed When |
|---|---|---|
| `id` | `UUID` on PostgreSQL, `CHAR(36)` on MySQL and SQLite (`INTEGER` when `id_type` is `"integer"`) | Primary key: a UUIDv7 Kirak generates on `INSERT` (see [`id_type`](#3-id_type)) |
| `created_at` | `TIMESTAMP` | Set to current UTC timestamp on `INSERT` |
| `updated_at` | `TIMESTAMP` | Updated to current UTC timestamp on `INSERT` and `UPDATE` |
| `deleted_at` | `TIMESTAMP` | Set on `delete` (soft delete); cleared on `restore` |

> **Note:** The names `or` and `or_groups` are also reserved by the filter query engine and cannot be used as field names.

---

## Field Types

Kirak provides database-agnostic data types that map to native types on MySQL, PostgreSQL, and SQLite:

| Type | PostgreSQL | MySQL | SQLite | Description & Validation |
|---|---|---|---|---|
| `string` | `VARCHAR(255)` | `VARCHAR(255)` | `VARCHAR(255)` | Short text. Length controlled by `max_length` |
| `text` | `TEXT` | `TEXT` | `TEXT` | Unbounded text for long descriptions or bodies |
| `integer` | `INTEGER` | `INT` | `INTEGER` | Whole numbers, 64-bit; a filter value outside that range returns `400 VALIDATION_ERROR` |
| `float` | `FLOAT` | `FLOAT` | `REAL` | Floating-point numbers |
| `decimal` | `NUMERIC` | `DECIMAL` | `DECIMAL` | Fixed-point numbers. Controlled by `precision` and `scale` |
| `boolean` | `BOOLEAN` | `TINYINT(1)` | `BOOLEAN` | True or false values |
| `timestamp` | `TIMESTAMP` | `TIMESTAMP` | `TIMESTAMP` | UTC timestamp |
| `datetime` | `TIMESTAMP` | `DATETIME` | `TIMESTAMP` | Date and time |
| `date` | `DATE` | `DATE` | `DATE` | Calendar date (`YYYY-MM-DD`) |
| `uuid` | `UUID` | `CHAR(36)` | `CHAR(36)` | Validated UUID, stored and returned as 36 lowercase characters. Use it for a field that points at another model's `id`. A filter value that is not a UUID returns `400 VALIDATION_ERROR` |
| `json` | `JSONB` | `TEXT` | `TEXT` | Any JSON value: an object, an array, a string, a number, `true` / `false`. Stored as JSON text and returned as the value written: the string `'{"a": 1}'` comes back as that string, not as an object. An equality filter matches the JSON value as given, so `?settings=5` from a query string matches the string `"5"`, not the number. |
| `email` | `VARCHAR(255)` | `VARCHAR(255)` | `VARCHAR(255)` | Validated email address syntax. Reserved domains are refused: `.test`, `.local`, `.localhost`, `.invalid`, `.onion`, `.arpa`. Use `example.com` addresses in tests |
| `file` | `VARCHAR(500)` | `VARCHAR(500)` | `VARCHAR(500)` | Path or URL to an uploaded file asset |
| `image` | `VARCHAR(500)` | `VARCHAR(500)` | `VARCHAR(500)` | Path or URL to an image asset |
| `multiselect`| `TEXT` | `TEXT` | `TEXT` | Stored as JSON array of selected strings |

---

## Field Properties

| Property | Type | Description |
|---|---|---|
| `type` | string | **Required.** One of the field types listed above. |
| `required` | bool | Rejects create/update if field is omitted or `null`. (Default: `false`). |
| `unique` | bool | Generates a unique database constraint. Checked on every write. |
| `searchable` | bool | Enables full-text search across this column via `GET /{model}/search`. Only valid for `string`, `text`, and `email`. |
| `sortable` | bool | Allows sorting by this field via `order_by`. (Default: `true`). |
| `default` | any | Value used when a `create` leaves the field out, and the column's database default. It must be a value of the field's type; a `json` field takes any JSON value, such as `{}` or `[]`. |
| `enum` | array | Strict list of allowed values. Non-matching values return `400 VALIDATION_ERROR`. |
| `max_length` | int | Maximum string length constraint. |
| `min_length` | int | Minimum string length constraint. |
| `pattern` | string | Regular expression constraint applied on `create` and `update` (e.g. `^[A-Z]{3}-\d{4}$`). |
| `min_value` | number | Minimum allowed numerical value. |
| `max_value` | number | Maximum allowed numerical value. |
| `precision` | int | Total number of digits for `decimal` fields. |
| `scale` | int | Decimal places for `decimal` fields. |
| `foreign_key`| bool | Indicates field references another model. |
| `relationship`| object | Defines join metadata for GraphQL: `{"model": "users", "foreign_key": "id"}`. |
| `renamed_from`| string or array | The old column this field takes over, so a migration renames that column and keeps its data instead of dropping it and adding an empty one. See [Renaming a Field](#renaming-a-field). |

---

## Renaming a Field

Fields are matched by name, so renaming one in the model file reads as two changes: the old
column dropped, a new empty one added. The data does not follow the name, and `kirak db
makemigrations` refuses the drop unless you pass `--allow-data-loss`, and a deploy asks again
before it applies it.

`renamed_from` names the old column the field takes over:

```json
{
  "posts": {
    "table": "posts",
    "schema": {
      "heading": {"type": "string", "max_length": 100, "renamed_from": "title"}
    },
    "indexes": [{"columns": ["heading"]}]
  }
}
```

A migration then applies `ALTER TABLE "posts" RENAME COLUMN "title" TO "heading"`, and the
column keeps its rows. It is not a drop, so a hosted deploy needs no `--allow-data-loss`.

Rename the column in the model's `indexes` and in any `access` condition that names it: those
are not rewritten for you, and `kirak validate` reports an `indexes` entry naming a column the
model no longer has. The indexes themselves keep working: an index on the column is repointed to
the new name, and the field's `UNIQUE` moves with it. An index created before the rename keeps
the name it was given, so it can read as `idx_posts_title` on a column now called `heading`,
until something rebuilds the table and the name is generated again. That is cosmetic.

The key names an old column, not a state, so the same model file suits a database at any
version:

| The database has | What a migration does |
|---|---|
| the old name only | renames the column, with its data |
| the new name already | nothing: it is already renamed |
| neither name | nothing: a new column, added as usual |
| both names | refuses: either column could hold the data |

So leave the key in place. Deleting it too early means a database that has not been renamed yet
drops the old column and adds an empty new one. For a field renamed more than once, list the
names newest first (`"renamed_from": ["heading", "title"]`); the first name the database still
has is the one renamed. The key is not stored in `migrations/models_snapshot.json`, which records
the columns the database has.

Renaming a **model** is different: keep its `table` key on the old table name and the table and
its data stay where they are.

---

## Model Settings

### 1. `table`
The physical SQL table name (must be a valid SQL identifier):
```json
{ "table": "blog_posts" }
```

### 2. `soft_delete`
When `true`, the `delete` operation updates `deleted_at` rather than dropping the row. All `fetch`, `search`, and `count` operations automatically exclude soft-deleted records (`WHERE deleted_at IS NULL`):
```json
{ "soft_delete": true }
```

### 3. `id_type`
The kind of primary key. By default every model's `id` is a UUIDv7 that Kirak generates, so ids cannot be guessed from one another and do not reveal how many rows a table has. A client cannot choose the id: an `id` sent on create is ignored.

| Value | Id |
|---|---|
| `"uuid7"` (default) | Time-ordered UUIDv7 (RFC 9562): it starts with the creation time in milliseconds, so ids sort by creation time and new rows go to the end of the primary key index, which keeps inserts into large tables fast |
| `"uuid"` | Random UUIDv4 |
| `"integer"` | Auto-increment integer, made by the database |

```json
{ "id_type": "integer" }
```

UUIDs are stored as `UUID` on PostgreSQL and `CHAR(36)` on MySQL and SQLite, and returned as 36-character lowercase strings. A field that points at a UUID id has type `uuid` (see [Relationships & Foreign Keys](#relationships--foreign-keys)).

Both UUID kinds share one column type, so a model can switch between `"uuid"` and `"uuid7"` without a migration: existing rows keep their ids and new rows get the new kind. A UUIDv7 reveals when the row was created; use `"uuid"` where that must stay private. A table's id cannot change between `"integer"` and a UUID kind: `kirak db makemigrations` and a deploy refuse it.

Kirak's own tables use UUIDv7 ids too, `users`, payments and scheduler jobs included, so a field that points at a user (`user_id`) has type `uuid`. Only Kirak's internal bookkeeping tables (rate limits, revoked tokens, cron locks) use integer ids.

### 4. `slug`
Overrides the URL path segment used by the CRUD router:
```json
{
  "table": "blog_posts",
  "slug": "articles"
}
```
Mounted endpoints: `GET /articles/fetch`, `POST /articles/create`, etc.

### 5. `indexes`
Declares single-column or composite database indexes created during migrations:
```json
{
  "indexes": [
    { "columns": ["user_id"] },
    { "columns": ["status", "created_at"] },
    { "columns": ["sku"], "unique": true }
  ]
}
```
Every model needs at least one entry (`kirak validate`: `index_missing`). The primary key and
unique fields are indexed automatically and do not count -- a model whose only lookups are by id
still needs an index for any other column used in a `WHERE` clause, access condition, or `ORDER
BY`. A query on an unindexed column scans the whole table; on the Workers/D1 free tier that scan is
billed per row read.

A write that repeats the values of a `"unique": true` index answers `400 VALIDATION_ERROR` naming
the index's columns and the values the write sent: `Validation failed for Company, Name: the
combination Company '7', Name 'Ops' already exists` (each column by its field `label`, else its
name). On a model with a `tenant` column, that column is left out when the index has other
columns, so a `["company_id", "name"]` index answers `Validation failed for Name: Name 'Ops'
already exists`. When the write did not send one of the named columns, the message is the generic
one for a refused constraint.

### 6. `tenant`
Makes the model tenant-scoped: Core limits every access rule of every role but `system` to rows of
the caller's tenants (see [Tenant Scoping](access-control.md#tenant-scoping)). The value is the
field that holds the row's tenant id, or `{"self": true, "creator_role": "<role>"}` on the tenant
table itself:
```json
{
  "tenant": "company_id",
  "schema": {
    "company_id": { "type": "uuid", "required": true,
                    "relationship": { "model": "companies", "foreign_key": "id" } },
    "name":       { "type": "string", "max_length": 100, "required": true, "label": "Name" }
  },
  "indexes": [{ "columns": ["company_id", "name"], "unique": true }]
}
```

`kirak validate` checks tenant models:

| Problem code | Reported when |
|---|---|
| `tenant_column_invalid` | The tenant column is not a field of the schema, not `required: true`, or not indexed (an index whose first column it is, or `foreign_key: true`) |
| `tenant_type_mismatch` | The tenant columns and the tenant table's `id` do not all have one type, or one is not `integer`, `uuid` or `string` (`uuid` and `uuid7` ids count as `uuid`) |
| `tenant_unique_field` | A field other than the tenant column is `unique: true`. A warning, an error under `strict_access` or `--strict`; not reported on the tenant table |
| `tenant_table_duplicate` | More than one model is the tenant table |
| `tenant_table_create_rule` | A `create` rule of the tenant table has a `condition` or `tenant_roles` |
| `tenant_table_upsert_rule` | The tenant table has an `upsert` rule for a role other than `system` |
| `tenant_table_system_fetch` | `system` cannot `fetch` the tenant table with no condition (a `system` rule, else the `*` rule) |
| `tenant_table_restore_rule` | The tenant table has a `restore` rule for a named role other than `system`, which never matches (warning) |
| `duplicate_access_rule` | Any model: an operation has two rules for one role (`*` included) |

Three problems also stop the app at startup: `duplicate_access_rule`, `tenant_roles` on a model
without `tenant` or on a `system` rule (`tenant_roles_misplaced`), and `{tenant_memberships}` in a
condition (`tenant_memberships_placeholder`).

#### Per-tenant uniqueness
`"unique": true` on a field means unique across the whole table, on every model. On a tenant model
that stops two tenants from holding the same value, and a duplicate tells the caller the value
exists in another tenant. For a value unique within each tenant, such as a project name, leave
`unique` off the field and add a unique index led by the tenant column, as above:
`{"columns": ["company_id", "name"], "unique": true}`. Its duplicate answers `Validation failed for
Name: Name 'Ops' already exists`, and an upsert can use it as its key. `unique: true` is not made
per-tenant automatically, because a field meant to be global (a public token) would silently become
shareable between tenants.

---

## Relationships & Foreign Keys

To enable relational joins in GraphQL without writing custom resolvers, declare relationships on the foreign-key column:

```mermaid
erDiagram
    USERS ||--o{ POSTS : "has many"
    POSTS ||--o{ COMMENTS : "has many"

    USERS {
        uuid id PK
        string email
    }
    POSTS {
        uuid id PK
        uuid user_id FK
        string title
    }
    COMMENTS {
        uuid id PK
        uuid post_id FK
        text body
    }
```

In `models/posts.json`:
```json
{
  "schema": {
    "user_id": {
      "type": "uuid",
      "required": true,
      "foreign_key": true,
      "relationship": {
        "model": "users",
        "foreign_key": "id"
      }
    }
  }
}
```

The field's type must match the values it points to: `uuid` for a model with UUID ids (the default), `integer` for a model whose `id_type` is `"integer"`, and the same type as the related field when `foreign_key` names a field other than `id`. A relationship is a SQL join, and PostgreSQL compares a `UUID` column only with another `UUID` column, so a `string` field cannot point at a UUID id. `kirak validate` reports a field of another type (`relationship_type_mismatch`).

`foreign_key` and `relationship` describe the link for GraphQL and the API docs only: Kirak creates no database `FOREIGN KEY` constraint and no index for the column. Nothing stops a row from pointing at a parent that does not exist, and deleting a parent leaves its children in place. Check the parent in a `before_create` hook if it must exist, delete children in an `after_delete` or `after_destroy` hook, and add an index in the model's `indexes` when you filter or join on the column. On a tenant model, a relationship to another tenant model is checked on every write but `system`'s: it must point at an existing row of the row's own tenant (see [Relationships stay in one tenant](access-control.md#relationships-stay-in-one-tenant)).

Kirak's GraphQL engine automatically resolves nested selections like:
```graphql
query {
  posts {
    title
    user_id {
      email
      first_name
    }
  }
}
```
