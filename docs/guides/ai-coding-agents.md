# Kirak for AI Coding Agents

Kirak is designed from the ground up for autonomous and collaborative AI coding agents (Claude Code, Grok Build, Codex, Gemini / Google Antigravity, GitHub Copilot).

Because Kirak applications are declarative (data schemas, access policies, modules, and background tasks are defined in structured JSON rather than imperative boilerplate), AI agents can build, refactor, and maintain production-grade APIs with extraordinary reliability.

---

## The Golden Rules for AI Agents

1. **Ask the CLI Instead of Guessing**: Kirak's CLI reports every module, provider setting, schema rule, and environment variable for the exact installed version. Never hallucinate configuration keys.
2. **Validate After Every Edit**: Always run `kirak validate --json` after modifying configuration or code.
3. **Kirak First, Python Last**: Implement functionality using declarative models, row-level access rules, built-in modules, and providers before writing custom Python hooks or FastAPI routes.
4. **Data Access Strictly Through the Facade**: Access application data strictly via `kirak.<operation>()` or `kirak.graphql()`. Never open raw database connections or execute unchecked SQL queries.

---

## Autonomous Agent Workflow

```mermaid
flowchart TD
    START["User Prompt / Feature Request"] --> INSPECT["1. Inspect Project Facts<br/>kirak info --json / kirak catalog --json"]
    INSPECT --> PLAN["2. Plan Schema & Access Rules<br/>Declare in models/*.json & kirak.json"]
    PLAN --> DRAFT["3. Test Draft (Pre-Write Validation)<br/>kirak validate models --file draft.json --json"]
    DRAFT --> VALID{"Draft Valid?"}
    VALID -->|No| FIX["Refine JSON according to problem codes"]
    FIX --> DRAFT
    VALID -->|Yes| WRITE["4. Write File to Disk"]

    WRITE --> CODE_VAL["5. Validate Entire Project & Code<br/>kirak validate --code --json"]
    CODE_VAL --> DRY_RUN["6. Review Migration SQL (Dry Run)<br/>kirak db makemigrations --dry-run --json"]
    DRY_RUN --> SAFE{"Schema Changes Safe?"}
    SAFE -->|Destructive| REVIEW["Halt & Prompt User for Confirmation"]
    SAFE -->|Safe| MIGRATE["7. Apply Migration<br/>kirak db makemigrations & kirak db migrate"]
    MIGRATE --> VERIFY["8. Verify Endpoints via GET /docs or API"]
```

---

## Agent Setup & Orientation Files

When `kirak new` scaffolds a project, it generates specialized assets for coding agents:

### 1. `AGENTS.md`

A standardized instruction file placed in the repository root. Most coding agents read `AGENTS.md` automatically upon launching in a workspace. It instructs the agent to:
- Use the virtual environment's executable (`.venv/bin/kirak` or `.venv\Scripts\kirak.exe`).
- Query facts using `--json` flags.
- Run `kirak validate` after every file operation.
- Inspect migrations before executing DDL.
- Handle `kirak deploy` results as in [Deploying: what an agent does with each result](#deploying-what-an-agent-does-with-each-result).

### 2. `KIRAK.md`

The project document: what the app does, its roles, models, modules and design decisions. `AGENTS.md` tells the agent to read it before starting work and to keep it current.

### 3. `CLAUDE.md` and `GEMINI.md`

Claude Code and Gemini CLI read their own file instead of `AGENTS.md`. Each holds only imports of `AGENTS.md` and `KIRAK.md` (`@AGENTS.md` in `CLAUDE.md`, `@./AGENTS.md` in `GEMINI.md`), so both tools load the same instructions. Write instructions in `AGENTS.md`, not in these files.

### 4. JSON Schemas (`.kirak/`)

Contains the JSON Schemas corresponding to the exact Kirak version installed:
- `manifest.schema.json`
- `model.schema.json`
- `agent.schema.json`
- `mcp.schema.json`

Every scaffolded `kirak.json` and `models/*.json` includes a `"$schema"` property referencing `.kirak/`, enabling schema compliance in editors and agent tool loops.

---

## Querying Project Facts via CLI

Agents should never guess parameter names or configuration options. Every facts command outputs a consistent JSON envelope with `--json`:

```json
{
  "kirak_version": "1.1.0",
  "command": "info",
  "ok": true,
  "data": { "..." },
  "problems": []
}
```

### Essential Fact Commands

| Command | Question Answered | Agent Usage |
|---|---|---|
| `kirak info --json` | What modules, models, agents, and migrations exist in this project? | Run at the start of any conversation to orient context. |
| `kirak modules [NAME] --json` | What operations, typed parameters, and hook events does this module offer? | Run before implementing a module feature. |
| `kirak providers MODULE [TYPE] --json` | What configuration keys, secrets, and pip extras does this provider need? | Run before configuring third-party providers. |
| `kirak env --json` | Which environment variables are required, and are they set? | Run before diagnosing runtime startup errors. (Masks secret values). |
| `kirak schema --print NAME` | What is the exact JSON Schema for models or manifests? | Run when verifying valid JSON properties. |
| `kirak db status --json` | Which migrations are pending or applied? | Run before applying schema migrations. |
| `kirak db makemigrations --dry-run --json` | What SQL will Kirak generate for the current model changes? | Run to review generated DDL before writing migration files. |
| `kirak db makemigrations --check --json` | Does every model change have a migration? | Run before finishing a task or deploying: `models_not_migrated` means a migration is still to generate. `kirak validate` gives it as a warning, which is expected until the migration of a model change is generated. |
| `kirak db makemigrations --merge --json` | How do I resolve a git conflict in `migrations/models_snapshot.json`? | Run during the merge instead of editing the file, then `git add` it. `snapshot_conflict` names what both sides changed: ask the user which definition to keep. |

---

### Modules the Catalog Describes

<!-- TABLE START: modules (generated by scripts/gen_reference.py; do not edit) -->

| Module | Install | Summary |
|---|---|---|
| `auth` | always on | Registration, login (password, OTP, social, MFA), JWT and API keys, email verification and password reset. Always enabled. |
| `ai` | `pip install "kirak[ai]"` | LLM prompts and agents (defined in agents/*.json) with native Kirak tools, conversations, cost caps and review loops, on pydantic-ai. |
| `integrations` | `pip install "kirak[integrations]"` | Users connect their own accounts (OAuth 2) or save API keys. App code calls the provider's API with an authenticated httpx client; Kirak holds and refreshes the tokens. |
| `mcp` | `pip install "kirak[mcp]"` | MCP servers for AI agents, one JSON file each in mcp/: the Kirak operations each server offers as tools, who may connect, and a rate limit. Served at /mcp/<name>/ (or the routes.module_prefixes path) over Streamable HTTP. |
| `monitoring` | `pip install "kirak[monitoring]"` | Request metrics, slow requests, captured logs, audit and AI run records in a local SQLite file, with retention and read endpoints for dashboards. |
| `notifications` | an extra per provider | Email, SMS, push, instant messages and outgoing webhooks through named provider instances, plus an in-app inbox and per-user channel preferences. |
| `payments` | an extra per provider | Payments through named provider instances: checkout, webhooks with signature checks, refunds, subscriptions, saved payment methods, marketplace payouts. |
| `scheduler` | an extra per provider | Background jobs and recurring tasks: enqueue, delay, retry with backoff, several queues and queue backends. |
| `storage` | `pip install "kirak[storage]"` | Image and file uploads through named provider instances, with type and size limits, compression, resizing and thumbnails. |
| `vector` | an extra per provider | Vector stores and embeddings for retrieval (RAG): indexes, upsert, delete, fetch, search and embed. No HTTP endpoints; call it from your own routes, hooks and agent tools. |

<!-- TABLE END: modules -->

---

## Validating Drafts Before Writing

Agents can validate draft configurations in memory without creating temporary files or touching the filesystem:

### 1. Test a Draft File via CLI

```bash
# Validate a draft model file against project schemas and relationships
kirak validate models --file ./draft_model.json --json
```

### 2. Test an In-Memory Override

```bash
# Validate how a proposed change to 'orders.json' interacts with existing models
kirak validate --override model:orders=./proposed_orders.json --json
```

### 3. Static Python Code Inspection

```bash
# Check Python hooks, custom routes, and imports without running code
kirak validate --code --json
```

`--code` parses Python files into ASTs to check:
- That hook listeners subscribe to valid model events (`before_create`, `after_update`).
- That imports reference existing Kirak modules or dependencies.
- That custom FastAPI routes do not shadow declarative Kirak endpoints.

---

## Running the Dev MCP Server (`kirak dev mcp`)

Kirak includes a built-in Model Context Protocol (MCP) server designed to connect directly to coding agents over standard input/output (`stdio`):

```bash
kirak dev mcp
```

It offers three groups of tools: `facts` (validate, schemas, catalog, env, migrations, format), `debug` (recent
errors, requests and agent runs from monitoring, and the running app's API docs) and `deploy` (deploy, login, env push,
logs). `--features facts,debug` offers only those groups, and `--read-only` leaves out every tool that changes
something (deploy, claim code, login, logout, env push, fmt). Fewer tools take less of the agent's context:

```bash
kirak dev mcp --read-only --features facts,debug
```

See [`kirak dev mcp`](../reference/cli.md#kirak-dev-mcp) for which tool is in which group.

### Supported IDE Integrations

<details>
<summary><strong>Claude Code Configuration</strong></summary>

```bash
claude mcp add --transport stdio kirak-dev -- .venv/bin/kirak dev mcp
```
</details>

<details>
<summary><strong>Grok Build Configuration (`.cursor/mcp.json`, read by the desktop app and the `grok` CLI)</strong></summary>

```json
{
  "mcpServers": {
    "kirak": {
      "command": ".venv/bin/kirak",
      "args": ["dev", "mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>VS Code Configuration (`.vscode/mcp.json`)</strong></summary>

```json
{
  "servers": {
    "kirak": {
      "type": "stdio",
      "command": ".venv/bin/kirak",
      "args": ["dev", "mcp"]
    }
  }
}
```
</details>

### MCP Tool Safety Gate

The dev MCP server filters exposed tools to protect developer environments:
- Sensitive operations (`login`, `register`, `verify_otp`, `create_api_key`) are tagged `tool_safe: false` in Kirak's catalog.
- The MCP server strictly blacklists these tools from LLM tool discovery, preventing credentials, private keys, and passwords from leaking into model prompt contexts.

---

## Database Migrations: The Agent Safety Protocol

When assisting users with schema changes, AI agents must adhere to the following sequence:

1. **Modify Model Definition**: Edit or create `models/<name>.json`.
2. **Dry Run Verification**: Execute `kirak db makemigrations --dry-run --json`.
3. **Inspect Output**:
   - If `data.drops` is not empty (tables or columns removed), **halt and warn the user**, naming each drop. Generate with `kirak db makemigrations <name> --allow-data-loss` only after their explicit approval.
   - If a problem is `unsafe_change`, the change cannot be applied safely to existing rows: change the model, or ask the user before drafting it with `--review` (the file then needs its commented SQL finished by hand before it can be deployed).
   - If safe, generate the migration: `kirak db makemigrations <name>`.
4. **Apply Migration**: Run `kirak db migrate`.
5. **Verify**: Check `kirak db status --json` to ensure zero pending migrations remain.

---

## Deploying: what an agent does with each result

`kirak deploy --json` returns the same envelope as every other command. An agent deploys only when the user asks, reads the `code` of each problem, and never retries a refused deploy unchanged. The project's `AGENTS.md` carries the same rules.

- **Never wait on a prompt.** `--json` never asks. Without it, pass `--no-input` or set `KIRAK_NO_INPUT=1` (`CI=true` works too): agent tools that run commands under a pseudo-terminal would otherwise get a menu that waits forever.
- **Do not block.** A deploy can take minutes. `kirak deploy --no-wait --json` (Dev MCP: `kirak_deploy` with `wait: false`) returns once the bundle is uploaded, with `data.job_id` and a `DEPLOY_RUNNING` warning; run `kirak logs --deploy JOB_ID --json` (Dev MCP: `kirak_logs` with `deploy_id`) until the state is `validated`, `rejected` or `failed`.
- **`next` and `hint`.** When a problem has `next`, it is the one command to run (for example `kirak login --no-wait`, `kirak logs --deploy JOB_ID --follow`, `git pull origin develop`). `hint` says what to do in words, for the user; its wording may change, so branch on `code`, never on `hint`.
- **`data.needs`: the user chooses.** `INSTANCE_REQUIRED`, `DATA_LOSS_BLOCKED` and `STUDIO_AHEAD` return `data.needs`: `{code, question, choices: [{label, flags, params, available, reason, price, run_first}]}`. Show the user the `question` and the available `choices` (with their `price`), and never pick one yourself. Run the chosen one's `run_first` if it has one, then deploy again with its `flags` (Dev MCP: its `params`). See [Scripts, CI and Agents](../reference/cli.md#scripts-ci-and-agents).
- **Prices before a choice.** `kirak deploy --options --json` (Dev MCP: `kirak_deploy_options`) lists where a new instance can run and what each costs, without deploying. Show them to the user before deploying with a type. Pass a type only when the user named it: without one Kirak Studio takes the one the plan includes, or the upload waits there as a draft (`DRAFT_WAITING`).
- **`CANCELLED`** means the user declined a question in the terminal: nothing was deployed. Do not deploy again unless they ask.

| Result | What the agent does |
|---|---|
| Deployed, with `claim_url`, `restricted` and `python_files` | The instance is unclaimed. Give the user the `claim_url` and tell them `kirak deploy claim-code` prints their claim code. `python_files` is how many custom Python files the bundle has. Do not redeploy: custom Python endpoints answer `403 INSTANCE_NOT_CLAIMED` (with the `X-Kirak-Restricted: custom_python_blocked` header) until the claim, and a redeploy does not change that. Wait for the user. |
| `DEPLOY_AHEAD` | A newer version is live that the local code does not include. Run the pull in `next` (it names the current branch) and deploy again: when the code includes the live version's commit, the CLI checks it and deploys, from a fresh clone or CI too (CI needs the full git history). There is no Studio PR to merge. When the message says Studio does not know that version's git commit, it was deployed from uncommitted code: ask for it to be committed and deployed again where it was deployed, then `git pull` and deploy again here. |
| `STUDIO_AHEAD` | Studio has edits the local code does not include. Usually Studio pushed them as a commit to the branch the user selected, and the message names that commit: `git pull` (or fetch and merge that branch) so the code has it, and deploy again; the CLI checks the commit and deploys by itself. When the message names a Studio PR instead (an older pending Studio edit), the user merges it first, then `git pull` and deploy again. When the project has no linked repo, the message says to link one in Studio. Add `--discard-studio-changes` only when the user says to drop Studio's edits. `data.needs` offers both. |
| `MISSING_KEYS` warning | The deploy went live, but keys the project needs are not set. Tell the user the key names exactly as listed; they add them in Studio or with `kirak env push`. Do not ignore the warning. |
| `UNCOMMITTED_CHANGES` warning | The deploy went live from code with uncommitted changes, so the version has no commit. Tell the user to commit and push it: until then a teammate's deploy stops with `DEPLOY_AHEAD`, and `git pull` cannot fix it. Do not commit for them unless they ask. |
| `models_not_migrated` | A model change has no migration, so nothing was uploaded. Fix each `unsafe_change` that follows it, name the drops to the user, then run the command in `hint`, commit the new file and deploy again. |
| `DATA_LOSS_BLOCKED` | The migration would drop tables or columns. List each one (the problems and `data.needs.question` name them) and ask the user. Pass `--allow-data-loss` (Dev MCP `kirak_deploy`: `allow_data_loss`) only after their explicit approval. |
| "The claim token is not valid for this project: the preview was claimed, or the token is another project's." (`NOT_LOGGED_IN`) | Log the user in (see below), then deploy again. |
| "Your preview expired; local files are not affected." (`PROJECT_NOT_FOUND`, or `JOB_NOT_FOUND` during the deploy) | The unclaimed instance's time ran out. `kirak deploy` again creates a new one; tell the user to log in first if they want to keep it. |
| `PREVIEW_NOT_CLAIMED` | The user is logged in (or `KIRAK_API_KEY` is set), but the folder still deploys a preview made without a login, which their account does not own yet. Nothing was deployed. Give the user the claim link in `hint` and the code from `next` (`kirak deploy claim-code`); deploy again only after they say they claimed it. |
| `PREVIEW_PENDING` | This machine already has an unclaimed preview from another folder. Nothing was deployed. Give the user the claim link in `hint`; claiming it logs the CLI in, so deploy again after they say they claimed it. Do not log in on their behalf. |
| `PROJECT_NOT_FOUND` (logged in) | The project in `.kirak/project.json` does not exist or the account cannot deploy it. Tell the user the ways out in `hint`; never delete `.kirak/project.json` yourself. |
| `KIRAK_VERSION_MISMATCH` | Studio deploys another Kirak version. Tell the user; `next` is the install command for Studio's version (`pip install kirak==X`; use the project's own installer, such as uv or poetry, when it has one). Never install a different version. |
| `STUDIO_UNREACHABLE`, `STUDIO_UNAVAILABLE` | Studio cannot take the deploy now; nothing was deployed and the live app is not affected. Deploy again later, not in a loop. `STUDIO_UNAVAILABLE` with `next` `kirak login --no-wait`: this Studio takes deploys only from an account; log the user in first. |
| `DEPLOY_FAILED` | The deploy did not go live. When `hint` says the problem is on Kirak's side, do not change the project's code: deploy again later. Otherwise fix what the app's last lines (`data.logs`) or `hint` say, with the user's agreement. |
| `VALIDATION_FAILED` | `kirak validate` found errors; nothing was deployed. The problems after it are the errors, each with its `file` and `path`: fix them, run `kirak validate --code --json` (`next`) until it reports none, then deploy again. |
| `INSTANCE_REQUIRED` | The project has more than one instance and none was named. Nothing was deployed. Ask the user which one (`data.needs.choices` offers each, with its name and type), then deploy again with the chosen one's flags, `--instance NAME` (MCP `kirak_deploy`: `instance`). Never pick one yourself. |
| `INSTANCE_NOT_FOUND` | The instance named does not exist; the message lists the ones that do. Ask the user. To make it, deploy again with `--instance NAME --type TYPE` (MCP `kirak_deploy`: `instance` and `type`) once the user chose the type; `kirak deploy --options` lists the types and their prices. |
| `NEEDS_ATTENTION` | The instance's settings have errors or miss keys. Tell the user the missing keys and each error exactly as listed, and the Studio page in `hint`, where they are fixed. Run `next` once the user has fixed them. |
| `DRAFT_WAITING` | The code and secrets are uploaded to a draft instance, but nothing is live: it waits for the user in Kirak Studio. Give them `data.draft_url` and say what `data.reason` asks for: `purchase` (buy the instance), `choose_type` (choose where it runs) or `cloud_credentials` (add their cloud's credentials). Studio deploys it once they finish. Do not deploy again and never choose for them. After a later code change, a deploy replaces the draft's code. |
| `INSTANCE_LIMIT` | The plan does not allow it; the message is the service's reason. Nothing was deployed. Tell the user: they upgrade the plan or free an instance in Kirak Studio. Do not retry until they say so. |
| `POLL_FAILED`, `JOB_TIMEOUT` | The CLI stopped waiting; the deploy may still be running in Studio. Run `next` (`kirak logs --deploy JOB_ID --follow`), or `kirak logs --deploy JOB_ID --json` until the state is final. Do not deploy again meanwhile. |
| `PROJECT_JSON_INVALID` | `.kirak/project.json` is not Studio's file (or Studio sent none). Do not delete it or deploy around it: a new file makes a second project. Tell the user; usually `git pull` brings Studio's copy. |

### Logging in

`kirak login` waits until the user approves the login in the browser, up to 15 minutes, which outlasts most agent
tool timeouts. An agent logs in without blocking:

1. `kirak login --no-wait --json` (Dev MCP: `kirak_login`) exits at once with `data.status` `pending`, the
   `verification_uri` (it already carries the code) and the `user_code`. Show both to the user.
2. `kirak login --wait --json` (Dev MCP: `kirak_login` with `wait: true`) waits at most 60 seconds (`--timeout`).
   While the user has not approved it returns `pending` again: call it again. `authenticated` means done.
3. `EXPIRED_TOKEN` or `ACCESS_DENIED`: start over with step 1. Every problem's `next` names the command to run.

With `KIRAK_API_KEY` set, no login is needed: the key is used, and `kirak login` warns `API_KEY_IN_USE`.
