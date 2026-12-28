# Contributing to Kirak

Thank you for contributing! This document covers everything you need to get started.

## Ways to contribute

- **Report a bug or request a feature** -- open a [GitHub issue](https://github.com/kirak-io/kirak/issues). Search first to avoid duplicates.
- **Ask a question or discuss an idea** -- use [GitHub Discussions](https://github.com/kirak-io/kirak/discussions).
- **Contribute code or docs** -- open a pull request (see below).

> [!WARNING]
> **Security vulnerabilities must not be reported publicly.**
> Do not open a public issue or pull request for a suspected vulnerability -- follow [SECURITY.md](SECURITY.md) for confidential disclosure.

## Before you start

- This repository is the **open-source Kirak runtime**. It does not include Kirak Studio (the hosted service), which is separate and proprietary.
- For anything more than a small fix, open an issue first so we can agree on the approach before you spend time on it.
- By participating you agree to our [Code of Conduct](CODE_OF_CONDUCT.md).

## Development setup

```bash
# Clone and enter the repo
git clone https://github.com/kirak-io/kirak.git
cd kirak

# Create a virtual environment
python -m venv kirak_venv
source kirak_venv/bin/activate   # Windows: kirak_venv\Scripts\activate

# Install with all optional dependencies and dev tools
pip install -e ".[all,all-databases,dev]"
```

## Running tests

```bash
# Unit tests, in parallel (no database server needed)
pytest -m "not integration" -n auto --timeout 120

# Single file
pytest tests/test_auth/test_login.py -v
```

Unit tests use mock DB fixtures defined in `tests/conftest.py` (and SQLite files in a
temporary directory). Integration tests run against live MySQL, PostgreSQL and SQLite and
are gated behind `KIRAK_INTEGRATION=1`. Start the databases with Docker, run the suite
serially (the tests share table names), then stop them:

```bash
docker compose -f tests/docker-compose.yml up -d --wait
KIRAK_INTEGRATION=1 pytest -m integration --timeout 120 --no-cov
docker compose -f tests/docker-compose.yml down -v
```

CI runs the unit tests on every supported Python (3.11 to 3.15) and the integration tests on
the oldest and newest. See `docs/guides/testing.md` for testing your own app.

## Building a wheel

```bash
python -m build                          # sdist, then the wheel from it
python scripts/check_wheel.py dist/*.whl # exit 1 if the wheel's modules differ from kirak/
```

Build the wheel through the sdist, as the release workflow does. A wheel built in the
working tree (`python -m build --wheel`, `uv build --wheel`, `pip wheel .`) packs
`build/lib`, which keeps modules deleted from `kirak/` since the last build; the wheel then
ships them and can fail on import; delete `build/` before such a build.
`tests/test_core/test_package_data.py` builds its wheel from a temporary copy of the source,
so running the tests does not create `build/`.

## Linting and formatting

```bash
ruff check kirak/ --select E9,F63,F7,F82,F811   # broken code: the check CI requires
```

The code does not yet pass the full `ruff` rule set, `black` or `mypy`, so CI does not require
them. Do not reformat code your change does not touch.

## Branching strategy

| Branch | Purpose |
|--------|---------|
| `main` | The next release. Every change lands here through a pull request |
| `feature/<name>` | New features |
| `fix/<name>` | Bug fixes |
| `security/<name>` | Security patches |

Branch from `main`. A release is a tag on `main`.

## Commit style

We follow [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<scope>): <short summary>

[optional body]
```

Types: `feat`, `fix`, `security`, `refactor`, `test`, `docs`, `chore`

Examples:
```
feat(auth): add PKCE to OAuth2 callback flow
fix(core): guard soft-delete clause against WHERE-in-column-name edge case
security(auth): remove MD5 password fallback
```

Keep the subject line under 72 characters. Write the body in present tense.

## Pull request checklist

Before opening a PR:

- [ ] Tests added or updated for every changed behaviour
- [ ] `pytest` passes locally
- [ ] The `ruff` check above reports no errors
- [ ] No `print()` statements added (use `logger.debug()`)
- [ ] No parameter values logged in SQL statements
- [ ] Type hints present on all new public functions/methods
- [ ] CHANGELOG.md updated under `[Unreleased]`
- [ ] All commits signed off (see **Sign off your commits** below)

> [!CAUTION]
> **Security-Sensitive Changes** (authentication, payments, cryptography, RLS access control):
> Tag a maintainer for an explicit security review before merging.

## Sign off your commits (Developer Certificate of Origin)

Kirak uses the **Developer Certificate of Origin (DCO)** -- a lightweight statement that you have the right to submit the code you're contributing. It is **not** a copyright assignment; you keep the copyright in your contribution, and it is licensed to the project under Apache License 2.0. Contribution model: **DCO, not a CLA** -- inbound license equals outbound license, and Sizmic cannot unilaterally relicense contributed code.

To sign off, add a `Signed-off-by` line to each commit:

```
Signed-off-by: Jane Developer <jane@example.com>
```

The easiest way is to use the `-s` flag:

```bash
git commit -s -m "Fix off-by-one in booking overlap check"
```

To sign off a series of commits you already made:

```bash
git rebase --signoff main
```

The name and email in the sign-off must match your commit author details and be a real identity (no anonymous or pseudonymous contributions). By signing off you certify the statement in the [DCO](https://github.com/kirak-io/kirak/blob/main/DCO) file. Every PR is checked for sign-off -- if yours is missing, add it with `git rebase --signoff` and force-push your branch.

## License of contributions

By contributing, you agree that your contributions are licensed under the **Apache License 2.0**, the same license as the project (see [LICENSE.md](LICENSE.md)).

## Code style

- Line length: 100 (enforced by Black)
- Python 3.11+ syntax only
- `async`/`await` for all I/O
- No `print()` -- use the module logger (`logger.debug()`, `logger.info()`)
- No feature flags or backward-compatibility shims -- just change the code
- No comments explaining *what* code does -- only *why* (hidden constraints, workarounds)
- SQL must use `dialect.placeholder(i)` -- never f-string interpolation of values
- Log SQL at `logger.debug()` -- never include parameter values

## Adding a new module or provider

For comprehensive step-by-step guides, refer to:
- [Adding a Module Guide](docs/contributing/adding-a-module.md) -- Module architecture, registration, catalog facts, and testing checklist.
- [Adding a Provider Guide](docs/contributing/adding-a-provider.md) -- Provider contracts, error normalization, credential checks, and fixtures.
- [Changing a Schema Guide](docs/contributing/changing-a-schema.md) -- Schema versioning, validation, and export workflow.
