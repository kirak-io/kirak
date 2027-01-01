# Changelog

All notable changes to the Kirak runtime will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.1.2] - 2027-01-01

### Added
- **`kirak gen types`.** Writes TypeScript types for a client of the API: each model's records, filters and CRUD operations, the enabled modules' routes, and custom routes by name. `--check` exits `1` when the file no longer matches the project, for CI. The file also types every client of the `kirak` npm package; `--no-register`, or `sdk.register: false` in `kirak.json`, turns that off for a second backend. See the [CLI Reference](docs/reference/cli.md#kirak-gen-types).
- **`sdk.types` in `kirak.json`.** Names the file `kirak gen types` writes. `kirak run` refreshes it when a model, `kirak.json` or a route changes, and the dev MCP server has a `kirak_sdk_types` tool.
- **`GET /types.ts`.** A running app answers the types `kirak gen types` writes, for a frontend in another repository. It follows `openapi.enabled` and `openapi.public`.

### Fixed
- **Raw SQL routes in `examples/database_agnostic.py` were open to anyone.** The user search returned every column of `users`, password hash included, without a login. The routes that use raw SQL are now for admins only, and the search returns named columns. If you copied them into an app, add the same guard.
- **A create, update or upsert without `data` answered 500 when a before-hook read `payload["data"]`.** The hook now gets an empty record, and the write answers 400 when fields are missing. A `data` that is not a record or a list is refused with 400 before the hooks run.
- **`thumbnails: true` on an image upload was refused with 400.** `kirak.storage.upload_image` and `POST /storage/upload/image` now make the sizes in `storage.default_thumbnails`, as documented.
- **Deleting a Pinecone index and recreating the same name right away failed with `VECTOR_INDEX_EXISTS`.** Pinecone deletes an index in the background, and `kirak.vector.delete_index` returned while the index was still listed. It now waits until the index is gone, within the provider's `ready_timeout` (default 120 seconds, `0` to not wait).
- **`kirak validate` failed on Windows with "An Application Control policy has blocked this file".** Smart App Control blocks the unsigned files of `rpds-py` 2026.12.2, which config validation needs. On Windows, Kirak now installs an earlier release. When Windows blocks any other package, the `kirak` command names it and the command that installs an earlier release.
- **`openapi.json` described the CRUD operations incompletely.** The write operations had no answer schema, `count` left out its `group_by` answer, every filter parameter was a string whatever its field's type, and `update` had no bulk form. All of them now match what the API takes and returns, so a generated client gets the right types.
- **A `multiselect` field with an `enum` was described as taking no value.** `openapi.json` and the CRUD tools of AI agents and MCP servers put the allowed values on the whole list instead of on its items, so no list matched. They are now on the items.
- **`openapi.json` described `id` in the answer of `PUT /notifications/inbox/read-all` as one id.** It is a list unless exactly one notification was marked.
- **The sample model of `kirak new` could not be searched.** `title` is now `searchable`. The model's `destroy` rule is gone: a soft-delete model refuses `destroy` to every role but `system`.
- **Examples.** They called `fetch`, `create`, `update` and `upsert` with an older payload form that Kirak refuses, so many of their routes failed. They now use the documented arguments. The shared `orders` model and `base_url` they need are included, `monitoring.py` and `scheduler.py` start with `python <file>`, and the revenue route in `payments.py` works and is for admins only. `basic_setup.py` is gone: `quickstart.py` covers it.
- **Routes in `examples/storage.py` and `examples/database_agnostic.py` that used missing models or columns.** The avatar, KYC, document and product image routes of `storage.py` now save to models that ship with the examples, and its admin routes check the caller before they store a file. The transfer and bulk insert routes of `database_agnostic.py` now work on `orders`.
- **Docs and README.** Model examples lacked the `indexes` every model needs, the order email hook read a field its result does not have, and several routes, commands, defaults and links were wrong.

## [1.1.1] - 2026-12-29

### Fixed
- **License text.** `LICENSE.md` is now the official Apache License 2.0 text. The file shipped with 1.1.0 had missing and reworded passages. The license itself has not changed: Kirak is Apache 2.0.

## [1.1.0] - 2026-12-29

The first public release. [API Stability](docs/reference/api-stability.md) says what the public
API is and what a version number promises.

### Added
- **CRUD engine.** Models declared in JSON are served as a REST and GraphQL API on PostgreSQL, MySQL and SQLite, with validation, search, soft delete, relationships and hooks.
- **Access rules.** Row- and field-level rules in each model, denied by default and enforced on every query.
- **Migrations.** `kirak db` plans, applies and tracks schema changes.
- **Authentication.** Email and password, 200+ social providers, native mobile sign-in, MFA, one-time codes, sessions and scoped API keys.
- **Payments.** 13 providers, with checkout, subscriptions, refunds, disputes and verified webhooks.
- **Notifications.** Email, SMS, push, chat, signed webhooks and an in-app inbox, with user preferences.
- **Storage.** Local disk and nine object stores, with signed URLs and image processing.
- **Scheduler.** Delayed and recurring jobs on the app's database, Redis or RabbitMQ, and Tick Mode for serverless hosts.
- **Integrations.** Users connect their accounts at other services with OAuth 2 or API keys.
- **AI agents, MCP servers and vector search**, declared in JSON.
- **Monitoring.** Metrics, request traces, logs and AI costs.
- **The `kirak` CLI.** Project scaffolding, validation, migrations, deploys to Kirak Studio, and a Dev MCP server for coding agents.
