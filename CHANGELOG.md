# Changelog

All notable changes to the Kirak runtime will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
