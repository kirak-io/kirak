## Summary

<!-- Describe what this PR changes and why. Link to the issue if one exists. -->

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Security fix
- [ ] Refactor
- [ ] Documentation
- [ ] Tests

## Checklist

- [ ] Tests added or updated for every changed behaviour
- [ ] `pytest` passes locally
- [ ] The `ruff` check in CONTRIBUTING.md reports no errors
- [ ] No `print()` statements added (use `logger.debug()`)
- [ ] SQL parameter values are never logged
- [ ] Type hints present on all new public functions/methods
- [ ] CHANGELOG.md updated under `[Unreleased]`

## Security

<!-- If this PR touches auth, payments, crypto, or any input validation: -->
- [ ] No new SQL injection vectors introduced (values are always parameterised)
- [ ] No secrets or credentials added to the codebase
- [ ] Rate limiting / access control considered for any new endpoints

> **Security vulnerabilities must not be filed as public issues.**
> See [SECURITY.md](../SECURITY.md) for the disclosure process.
