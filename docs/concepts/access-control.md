# Access Control & Row-Level Security

Kirak enforces a zero-trust, **deny-by-default** access control model. Every request is evaluated by the stateless `AccessPolicyEngine` before any SQL query is constructed or executed.

---

## Deny by Default

Access rules are declared in the model's `"access"` block:

| Model Configuration | Runtime Behavior |
|---|---|
| `"access"` block present | Deny-by-default. Only operations and roles explicitly declared are permitted. |
| No `"access"` block | **Completely locked.** All operations return `403 PERMISSION_DENIED` for all roles. |

> **Production Tip (`strict_access`):** Set `"strict_access": true` in `kirak.json`. Any model missing an `"access"` block will cause the application to fail at startup rather than throwing runtime 403 errors in production.

---

## Access Policy Decision Pipeline

Every incoming operation runs through the exact decision tree below:

```mermaid
flowchart TD
    Req["Incoming Operation Request<br/>(e.g., PUT /tasks/update)"] --> CheckAccess{"Does model have an 'access' block?"}
    CheckAccess -- No --> DenyNoAccess["403 PERMISSION_DENIED<br/>(Locked: No open mode)"]
    CheckAccess -- Yes --> CheckOp{"Is operation explicitly listed?"}
    CheckOp -- No --> DenyNoOp["403 PERMISSION_DENIED<br/>(Operation not exposed)"]
    CheckOp -- Yes --> MatchRole{"Does caller's role match a rule?<br/>1. Exact Match<br/>2. Wildcard '*'"}
    MatchRole -- No Match --> DenyRole["403 PERMISSION_DENIED<br/>(Role unauthorized)"]
    MatchRole -- Matches Rule --> CheckRLS{"Is 'condition' defined in rule?<br/>(e.g. user_id = {user_id})"}
    CheckRLS -- Yes --> AppendRLS["Append Parameterized WHERE Fragment<br/>(Enforces Row-Level Security)"]
    CheckRLS -- No --> CheckFields
    AppendRLS --> CheckFields{"Are 'access.fields' defined?"}
    CheckFields -- Yes --> ApplyFields["Filter readable / writable fields"]
    CheckFields -- No --> AllowFull["All fields accessible"]
    ApplyFields --> AllowFull
    AllowFull --> Exec["Execute Database Query"]
```

---

## Roles

A caller's role is stored in `users.role` and encoded in their signed JWT access token.

### Built-In Roles:
| Role | Description |
|---|---|
| `guest` | Unauthenticated requests (no `Authorization` header present). Cannot be assigned to a user account. |
| `user` | Default role assigned to all new user registrations. |
| `admin` | Full administrator privileges across models and admin endpoints. |
| `agent` | Used by coding agents or background worker profiles. |
| `system` | Internal Kirak runtime code running within `with as_system():`. Cannot be assigned to accounts or acquired via tokens. |

System calls (scheduler jobs with `run_as: "system"`, webhook hooks, code inside `with as_system():`) follow the model's access rules like any role: a model must grant `{"role": "system"}` for each operation they use. System has no `user_id` or other claims, so a rule whose condition needs one, such as a `*` rule with `owner_id = {user_id}`, can match no row for it: that call is refused with `403` like a role with no rule, instead of answering on zero rows. A condition with a branch system can meet (`user_id = {user_id} OR user_id IS NULL`) still applies. Create is not refused this way, since it sets the condition's columns on the new row.

### Custom Application Roles:
You can define any lowercase alphanumeric role (e.g. `"manager"`, `"support"`, `"billing"`, `"editor"`). Assign it to a user account via an admin action or direct database update:

```python
from kirak.core.context import as_system

with as_system():
    await kirak.update("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"}, {"role": "support"})
```
The new role takes effect on the user's next token refresh.

---

## The `access` Policy Block

```json
{
  "access": {
    "fetch":   [{ "role": "admin" }, { "role": "*" }],
    "create":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "update":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "delete":  [{ "role": "user", "condition": "user_id = {user_id}" }, { "role": "admin" }],
    "destroy": [{ "role": "admin" }]
  }
}
```

### Rule Evaluation Order:
1. **Exact Role Match:** If `current_user.role == rule.role`, this rule is applied immediately.
2. **Wildcard Match (`*`):** Matches any authenticated user or guest. Applied only if no exact role match exists.
3. **Deny:** If neither matches, Kirak rejects the request with `403 PERMISSION_DENIED`.

List each role at most once per operation: Core applies only one rule per role, so a second one stops the app at startup and is an error in `kirak validate` (`duplicate_access_rule`). To allow a role several kinds of rows, join the conditions with `OR` in its one rule.

---

## Row-Level Security (RLS)

Adding a `"condition"` string to an access rule restricts database rows using a parameterized SQL `WHERE` fragment:

```json
{
  "fetch": [
    { "role": "user", "condition": "user_id = {user_id}" },
    { "role": "admin" }
  ]
}
```

- When a regular user queries `/tasks/fetch`, Kirak automatically appends:
  ```sql
  WHERE user_id = $1 AND deleted_at IS NULL
  ```
- `{user_id}` is extracted directly from the verified JWT `sub` claim.
- Admins have no condition, so they see all rows across all users.

### Safe-Deny on Missing Claims:
If a placeholder references a claim missing from the token, the value resolves to SQL `NULL`. Because `column = NULL` matches zero rows, the query safely fails closed.

### Ownership Injection on `create`:
When `create` contains a simple equality condition like `"user_id = {user_id}"`, Kirak **automatically injects the caller's user ID into the INSERT statement**. The caller does not need to send `user_id` and cannot overwrite it.

The injected owner alone is enough for a row: a model whose other fields only the app writes (a
balance, a cart, a subscription record, all `write: ["admin", "system"]` or set by a
`before_create` hook) is created with `{"data": {}}`, and those fields take their defaults. A
create with no data on a model with no such condition is refused (`No data provided for
creation`), and so is one that sends only fields the caller may not write.

---

## Field-Level Security (`access.fields`)

Control read and write permissions on individual columns using `access.fields`:

```json
{
  "access": {
    "fetch": [{ "role": "*" }],
    "create": [{ "role": "user" }],
    "fields": {
      "salary": {
        "read":  ["admin", "hr"],
        "write": ["admin"]
      },
      "internal_notes": {
        "read":  ["admin"],
        "write": ["admin"]
      },
      "password_hash": {
        "read":  [],
        "write": []
      }
    }
  }
}
```

### Field-Level Rules:
- **`read: ["admin"]`**: Only users with the `admin` role receive this column in `fetch`, `search`, or GraphQL queries. For other roles, the field is stripped from responses.
- **`read: []`**: Completely hidden from all external roles (useful for sensitive tokens or hashes).
- **`write: ["admin"]`**: Only admins can set or update this column. A `before_create` or `before_update` hook can still set it for any caller -- see [Setting fields the caller may not write](hooks.md#setting-fields-the-caller-may-not-write).
- **`write_error`**: Customize the rejection message when an unauthorized user attempts to update a restricted column:
  ```json
  "status": {
    "read": ["*"],
    "write": ["admin"],
    "write_error": "Status can only be updated by reviewers via the approval endpoint."
  }
  ```

---

## Common Security Patterns

### 1. Public Read, Authenticated Author Write (Blog / Forum)
```json
{
  "access": {
    "fetch":   [{ "role": "*" }],
    "search":  [{ "role": "*" }],
    "create":  [{ "role": "user", "condition": "author_id = {user_id}" }, { "role": "admin" }],
    "update":  [{ "role": "user", "condition": "author_id = {user_id}" }, { "role": "admin" }],
    "delete":  [{ "role": "user", "condition": "author_id = {user_id}" }, { "role": "admin" }],
    "destroy": [{ "role": "admin" }]
  }
}
```

### 2. Multi-Tenant Isolation (Companies, Workspaces, Teams)
```json
{
  "tenant": "company_id",
  "access": {
    "fetch":  [{ "role": "user" }, { "role": "system" }],
    "create": [{ "role": "user" }, { "role": "system" }],
    "update": [{ "role": "user" }, { "role": "system" }]
  }
}
```

Core limits every rule but `system`'s to rows of the caller's tenants. See [Tenant Scoping](#tenant-scoping).

---

## Tenant Scoping

A multi-tenant app (companies, workspaces, teams) marks each model whose rows belong to one tenant with a model-level `tenant` key. Core keeps a membership table, looks up the caller's tenants on every call, and limits every access rule of every role but `system` to rows of those tenants. The limit is applied where access is resolved, so it holds on every route: REST, GraphQL queries, joins and mutations, bulk writes, and the Python facade.

### Declaring tenant models

`tenant` takes one of two forms:

| Value | Meaning |
|---|---|
| `"company_id"` | The name of the field that holds the row's tenant id. The field must be `required: true` and indexed (an index whose first column it is). |
| `{"self": true, "creator_role": "owner"}` | This model is the tenant table: its `id` is the tenant id, and a user who creates a row becomes a member of it with `creator_role`. At most one per app; an app does not need one. |

Every tenant-scoped model carries its own tenant column, child tables included, so each read stays one indexed `IN` on the table itself. A tenant table, a project model and a task model under the projects:

```json
{
  "companies": {
    "table": "companies",
    "tenant": { "self": true, "creator_role": "owner" },
    "soft_delete": true,
    "schema": {
      "name": { "type": "string", "max_length": 100, "required": true }
    },
    "indexes": [{ "columns": ["created_at"] }],
    "access": {
      "fetch":   [{ "role": "user" }, { "role": "system" }],
      "create":  [{ "role": "user" }, { "role": "system" }],
      "update":  [{ "role": "user", "tenant_roles": ["owner"] }, { "role": "system" }],
      "delete":  [{ "role": "user", "tenant_roles": ["owner"] }, { "role": "system" }],
      "restore": [{ "role": "system" }]
    }
  },
  "projects": {
    "table": "projects",
    "tenant": "company_id",
    "schema": {
      "company_id": { "type": "uuid", "required": true, "label": "Company",
                      "relationship": { "model": "companies", "foreign_key": "id" } },
      "name":       { "type": "string", "max_length": 100, "required": true, "label": "Name" }
    },
    "indexes": [{ "columns": ["company_id", "name"], "unique": true }],
    "access": {
      "fetch":   [{ "role": "user" }, { "role": "system" }],
      "create":  [{ "role": "user" }, { "role": "system" }],
      "update":  [{ "role": "user" }, { "role": "system" }],
      "destroy": [{ "role": "user", "tenant_roles": ["owner"] }, { "role": "system" }]
    }
  },
  "tasks": {
    "table": "tasks",
    "tenant": "company_id",
    "schema": {
      "company_id": { "type": "uuid", "required": true,
                      "relationship": { "model": "companies", "foreign_key": "id" } },
      "project_id": { "type": "uuid", "required": true, "label": "Project",
                      "relationship": { "model": "projects", "foreign_key": "id" } },
      "owner_id":   { "type": "uuid", "required": true },
      "title":      { "type": "string", "max_length": 200, "required": true }
    },
    "indexes": [{ "columns": ["company_id", "project_id"] }],
    "access": {
      "fetch":   [{ "role": "user" }, { "role": "system" }],
      "exists":  [{ "role": "user" }, { "role": "system" }],
      "create":  [{ "role": "user", "condition": "owner_id = {user_id}" }, { "role": "system" }],
      "update":  [{ "role": "user" }, { "role": "system" }],
      "destroy": [{ "role": "user" }, { "role": "system" }]
    }
  }
}
```

All tenant columns, and the tenant table's `id`, must have one type: `integer`, `uuid` or `string` (a tenant table with UUID ids, the default, counts as `uuid`). `kirak validate` checks the tenant models (see [Defining Models](models.md#6-tenant)).

### The filter Core applies

For every caller but `system`, a tenant model's rule becomes:

```sql
(<the rule's condition>) AND company_id IN ($1, $2)   -- the caller's tenants
company_id IN ($1, $2)                                -- a rule without a condition
id IN ($1, $2)                                        -- on the tenant table
1 = 0                                                 -- a caller in no tenant, and every guest
```

- A rule without a condition means "every row of the caller's tenants", not "every row".
- A rule's `condition` only narrows (`owner_id = {user_id}`). It is wrapped in parentheses, so an `OR` in it cannot reach rows of another tenant. Rules never name the tenant column, and no placeholder holds the tenants: `{tenant_memberships}` in a condition fails at startup (`tenant_memberships_placeholder`).
- Reads return rows of all the caller's tenants. A client narrows them with a filter (`/projects/fetch?company_id=7`); a filter naming another tenant returns nothing.
- An `update`, `delete`, `destroy` or `restore` of another tenant's rows matches nothing and gets the usual zero-row answer (`200`, count `0`).
- A bulk update (a list of records) is refused for every caller the filter applies to, so on a tenant model only `system` runs one.

### `tenant_roles`

A rule's `tenant_roles` limits it to the tenants where the caller's membership role is one of the listed roles. Without it, every tenant the caller belongs to counts. With the `companies` rules above, a user who is `owner` of company 1 and `member` of company 2 reads both and updates only company 1.

Role names are the app's own strings: Core defines none and writes only the `creator_role` given on the tenant table. `tenant_roles` on a model without `tenant`, or on a `system` rule, fails at startup (`tenant_roles_misplaced`).

Core applies one rule per role per operation (the caller's exact role, else `*`), so `tenant_roles` selects which tenants a rule covers; it cannot give owners and members different conditions in one operation. Two rules for one role on one operation stop the app at startup (`duplicate_access_rule`). For writes, use the [role-based write recipe](#role-based-writes) below.

### Which tenant a create gets

For every caller but `system`, each new row's tenant is resolved against the tenants the `create` rule covers (after `tenant_roles`):

| The record | Result |
|---|---|
| Names its tenant column | Kept when it is one of those tenants, else `403` |
| Leaves it out, and points a relationship field at a row of a tenant model (its parent) | The parent's tenant |
| Leaves it out, with no parent | The caller's default membership (`is_default`) when the rule covers it; else the rule's only tenant; else `400` (`Name the tenant of the new row: 'company_id' is required`) |

A caller with no tenant the rule covers gets `403`. Two default memberships count as none (and log a warning). The rule's own condition still applies as before: `owner_id = {user_id}` is set from the caller. A bulk create resolves each record; a record that cannot have a tenant refuses the whole bulk create. Bulk create is allowed when the `create` rule has no condition or a simple `field = {claim}` one.

`system` gets no resolution: it writes the tenant column it sends, and the column is `required: true`.

### The tenant column is read-only

A row's tenant is set when it is created. For every caller but `system`:

- An `update` or `restore` whose data contains the tenant column answers `400` (`'company_id' cannot be changed: it is the row's tenant`), even when the caller belongs to both tenants.
- An `upsert` never writes the tenant column when it updates. A tenant the caller sends in `data` (or that comes from a parent) and that is not one of the upsert's key columns must be the existing row's tenant, else `403` and the row is left as it is. A tenant that is a key column, or that Core chose, is not compared.
- Key a tenant model's upserts on a `(tenant column, field)` unique index: `{"where": {"company_id": 7, "name": "Ops"}, "data": {...}}`. An upsert keyed on `id` answers `403` when the id belongs to another tenant's row.

Moving a row to another tenant is a `system` update. Its child rows are not moved.

### Relationships stay in one tenant

On a tenant model, every relationship field that points at another tenant model (the tenant table included, for example a `billing_company_id`) must point at a row of the row's own tenant. For every caller but `system`, on `create`, `update`, `upsert` and `restore`:

- A parent that does not exist and one outside the caller's tenants get the same `400` (`Validation failed for Project: no record '42' in your tenants`), so the answer does not tell whether a row exists in another tenant.
- Parents in different tenants, or a parent in another tenant than the one the record names, answer `400`.
- An `update` or `restore` that sets a relationship field to a parent of tenant P reaches only rows of tenant P: moving a task under a project of another of the caller's tenants changes no row.
- A `null` value is not checked.

Each check is one indexed read per relationship field per write (per batch for a bulk create), read as `system`.

### `system` and `admin`

`system` (code inside `with as_system():`, scheduler jobs that run as system) is outside tenancy: Core applies no tenant filter, no create resolution and no relationship check to it, so system jobs work across all tenants. The model's rules still decide what `system` may do: it needs a `system` rule, or a `*` rule, for each operation. No token can carry the `system` role.

`admin` is limited to its own memberships like any role, with its own rule or under `*`. No rule reaches rows outside the caller's tenants; cross-tenant work, such as a support console, runs under `as_system()` in app code that checks the caller first.

### The membership table

An app with at least one tenant model gets the built-in table `auth_tenant_members`, created by `kirak db makemigrations` like any new table:

| Field | Type | Notes |
|---|---|---|
| `user_id` | integer | The member; relationship to `users` |
| `tenant_id` | the type of the app's tenant columns | Relationship to the tenant table when the app has one (GraphQL joins). For `string` columns it takes the largest `max_length` among them |
| `role` | string, `max_length` 64 | The member's role in this tenant, as the app names it |
| `is_default` | boolean, default `false` | The tenant a create uses when it names none |

`(tenant_id, user_id)` is unique. Rows are deleted for good (no soft delete), and the query cache is off for the table. Once the table exists, `kirak db makemigrations` refuses a change of the tenant id type (`unsafe_change`, see [`kirak db makemigrations`](../reference/cli.md#kirak-db-makemigrations)).

The table has CRUD routes (`/auth_tenant_members/fetch`, ...) and is itself scoped by `tenant_id`:

| Role | May |
|---|---|
| `user` | `fetch`, `count` and `exists` the rows of their own tenants: their own memberships and their teammates'. A client builds a tenant switcher (role and default per tenant) and a member list from them |
| `admin` | Every operation, on the rows of the tenants the admin belongs to |
| `system` | Every operation |

Users cannot write memberships, not even their own; an app adds, removes and changes members as `system` (see [Managing members](#managing-members)). `users` stays readable only row by row by its owner, so member names come from an app table (for example `profiles`, below).

**The lookup.** Every call by a caller with a `user_id`, other than `system`, reads the caller's memberships (as `system`, through the model operations) and puts them on the caller as `tenant_memberships`:

```python
[{"tenant_id": 1, "role": "owner", "is_default": True},
 {"tenant_id": 2, "role": "member", "is_default": False}]
```

- Memberships of a tenant that is soft-deleted or gone are left out, so deleting a tenant cuts its members off from it and its rows at once.
- A `before_*` or `after_*` hook of any module reads the list from `get_user_context()["tenant_memberships"]`. The `Caller` of a custom route does not carry it; read `auth_tenant_members` as the caller instead. A list code puts on a caller with `user_context()` is replaced: code cannot widen anyone's tenants, and `as_system()` stays the one override.
- In a request the list is cached per user, outside a transaction. A write to `auth_tenant_members` or the tenant table through Kirak, by any caller, clears the request's cached lists (again when the enclosing transaction commits), so a route that adds a member as `system` and then acts as that user sees the new tenant. Inside `@kirak.transaction()` the lookup reads on the transaction's connection, sees rows written earlier in it, and caches nothing.
- In a GraphQL mutation, a root field that writes to either table reloads the caller's list before its read-back and the next root field, so `createCompany` returns the new company and a second root field can create a project in it.
- A user with 1000 or more memberships gets an error (`TENANT_MEMBERSHIPS_LIMIT`) instead of a cut list.
- An app without tenant models does no lookup.

### The tenant table

A `user` create on the tenant table inserts the tenant and the creator's membership (`user_id` from the caller, never from data; `role` is `creator_role`; `is_default` when the caller has no default yet) in one transaction, or one batch on a database without transactions: both rows are written or neither. A `system` create inserts the tenant alone.

- Its `create` rules take no condition and no `tenant_roles` (the new tenant is in no one's list yet). No `create` rule for `user` means users cannot create tenants.
- Bulk create and upsert are `system` only.
- `system` must be able to `fetch` it with no condition (a `system` rule, or a `*` rule), since the lookup reads it as `system`.
- A soft delete keeps the memberships; the tenant leaves every member's list. Restoring it is a `system` action: `kirak validate` warns about a `restore` rule for a named role other than `system`, which can never match. An "undo delete" is an app function that checks the caller and restores as `system`.
- A destroy deletes the tenant's memberships in the same write.
- The creator's membership and the memberships a destroy deletes are written on the tenant write's own connection and run no `auth_tenant_members` hooks. To audit or notify on them, use the tenant table's `after_create` and `after_destroy` hooks.

Limit tenant creation in a `before_create` hook on the tenant table:

```python
from kirak import PermissionDenied
from kirak.core.context import get_user_context

def register(kirak):
    @kirak.on("companies").hook("before_create")
    async def at_most_three_companies(payload):
        caller = get_user_context()
        if caller is None:  # system: admin-made or provisioned tenants
            return payload
        owned = [m for m in caller.get("tenant_memberships") or [] if m["role"] == "owner"]
        if len(owned) >= 3:
            raise PermissionDenied("You can own at most three companies")
        return payload
```

Flows where someone else makes the tenant (an admin console, a sign-up that matches the email domain) create it as `system` and then create the membership as `system`.

### Managing members

Core ships no invitation flow. These functions run as `system`; the app calls them from its routes after checking the caller, for example that the caller is an owner of the company (read `auth_tenant_members` as the caller: only rows of the caller's own tenants come back).

```python
from kirak import NotFoundError, PermissionDenied
from kirak.core.context import as_system

def register(kirak):
    async def require_owner(caller_id, company_id):
        mine = await kirak.fetch("auth_tenant_members", {"tenant_id": company_id, "user_id": caller_id})
        if not mine["data"] or mine["data"][0]["role"] != "owner":
            raise PermissionDenied("Only an owner of the company manages its members")

    async def add_member(caller_id, company_id, user_id, role="member"):
        await require_owner(caller_id, company_id)
        with as_system():
            return await kirak.create("auth_tenant_members",
                                      {"tenant_id": company_id, "user_id": user_id, "role": role})

    async def remove_member(caller_id, company_id, user_id):
        await require_owner(caller_id, company_id)
        with as_system():
            return await kirak.destroy("auth_tenant_members", {"tenant_id": company_id, "user_id": user_id})

    async def leave_company(caller_id, company_id):
        with as_system():
            return await kirak.destroy("auth_tenant_members", {"tenant_id": company_id, "user_id": caller_id})

    # One default per user: clear the old one and set the new one in one transaction.
    @kirak.transaction()
    async def set_default_company(caller_id, company_id):
        with as_system():
            await kirak.update("auth_tenant_members", {"user_id": caller_id, "is_default": True},
                               {"is_default": False})
            result = await kirak.update("auth_tenant_members", {"user_id": caller_id, "tenant_id": company_id},
                                        {"is_default": True})
        if not result["data"]["updated_count"]:
            raise NotFoundError("You are not a member of this company")
```

Member names: keep them in an app model, for example `profiles` (`user_id`, `display_name`), whose read rules decide who sees which names, and match its rows to the membership rows by `user_id`.

### Role-based writes

"Owners change any task of their company, members only their own" is one rule per operation plus a `before_update` / `before_delete` hook (here `before_destroy`, since `tasks` has no soft delete) that reads `caller["tenant_memberships"]`. The hook refuses the write when it would reach a task of a company where the caller is not an owner and that is not the caller's own:

```python
from kirak import PermissionDenied
from kirak.core.context import get_user_context

def register(kirak):
    async def owners_or_own_tasks(payload):
        caller = get_user_context()
        if caller is None:  # system
            return payload
        owned = [m["tenant_id"] for m in caller.get("tenant_memberships") or [] if m["role"] == "owner"]
        others = {**(payload.get("where") or {}), "owner_id__ne": caller["user_id"]}
        if owned:
            others["company_id__not_in"] = owned
        if (await kirak.exists("tasks", others))["data"]["exists"]:
            raise PermissionDenied("Members change only their own tasks")
        return payload

    kirak.on("tasks").hook("before_update")(owners_or_own_tasks)
    kirak.on("tasks").hook("before_destroy")(owners_or_own_tasks)
```

The `exists` call runs as the caller, so it already sees only the caller's tenants. `before_*` hooks run on REST, the facade and GraphQL mutations. This recipe covers writes only: GraphQL joins read related models without running their hooks, so a read hook cannot scope reads.

### Limitations

- **Read rules cannot differ by tenant role.** "Managers see every task, members only their own" cannot be declared: one rule per role per operation, and the hook recipe covers writes only.
- **No rule reaches outside the caller's tenants**, for example "tenant member or the row's owner in any tenant". Cross-tenant work runs under `as_system()`.
- **Guests see no rows of a tenant model.** Public per-tenant content (a storefront, a public board) needs a custom route or a model without `tenant`.
- **No "active tenant".** Reads return all the caller's tenants; the client filters on the tenant column and names the tenant on create.
- **Bulk update** (a list of records) on a tenant model is `system` only.
- **`unique: true` stays unique across all tenants.** A duplicate tells the caller the value exists in another tenant, and two tenants cannot hold the same value. Use a `(tenant column, field)` unique index for uniqueness per tenant (see [Per-tenant uniqueness](models.md#per-tenant-uniqueness)).
- **An upsert keyed on `id`** answers `403` for another tenant's row.
- **A membership changed with raw SQL** (`kirak.execute_query`) is not seen by the rest of the current request.
- **Hooks on `auth_tenant_members` and the tenant table run on every lookup** (as `system`, with no caller in `get_user_context()`) and shape access decisions: an `after_fetch` hook that drops rows removes tenants from callers' lists. A hook there that calls Kirak without `as_system()` during a request raises an error naming the problem, instead of starting the lookup again.
- **The creator's membership and the memberships deleted with a tenant run no membership hooks**; use the tenant table's hooks.
- **The tenant id type cannot change** once the membership table exists.
- **Restoring a deleted tenant** is a `system` action.
- **Sub-tenants, invitations and membership history** are app models, written as `system`.
- **Split deployments.** The account purge deletes the user's memberships in the service that has the tenant models. With `create_auth_app()` and separate app services, the purge does not reliably reach app-side data, memberships included.
- **Cost.** The lookup is one read of `auth_tenant_members`, plus one of the tenant table when the app has one, per user per request.

---

## The Caller in Custom Routes

Kirak's request middleware makes every request the current one, so a facade call in your own
FastAPI route already runs as that request's caller. To read the caller, or to refuse a request
before the route does any work, use the same dependencies Kirak's own routes use:

```python
from fastapi import Depends
from kirak import Caller

@app.get("/my-orders")
async def my_orders(caller: Caller):                   # any caller, guest included
    return await kirak.fetch("orders", {"status": "pending"})

@app.post("/reports")
async def report(caller: dict = Depends(kirak.auth.requires("User"))):
    ...
```

| Dependency | Behaviour |
|---|---|
| `Caller` | The caller as a dict. Accepts a Bearer JWT, an API key as the Bearer token, or the auth cookie; a request without a credential is a guest. A credential that is present but invalid answers 401 |
| `kirak.auth.requires(level)` | The same caller, after checking the access level (`Guest`, `User`, `Admin` or `System`): 401 `MISSING_TOKEN` without a credential, 403 `PERMISSION_DENIED` when the caller's level is too low |

The caller dict has these keys:

| Key | Value |
|---|---|
| `user_id` | The user's id; `None` for a guest |
| `role` | The user's role, or `guest` |
| `email` | The user's email (signed-in callers) |
| `token` | The access token for a JWT caller; `None` for an API key or a guest |
| `api_key_scopes` | API key callers only: the key's scopes (for example `["mcp:support"]`), or `[]` for a key without scopes. See [API Keys](../authentication/core-auth.md#api-keys) |
