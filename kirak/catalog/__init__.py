# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak.catalog -- every fact about Kirak's modules and providers, from one source.

    installed_catalog()      everything this Kirak version knows
    project_catalog(root)    the same, plus what one project enables and configures
    required_extras(root)    the pip extras one project needs to run
    env_requirements(root)   the environment variables one project needs (names only)
    modules() / module()     module summaries / one module in full
    providers() / provider() providers of a module / one provider in full

All return plain JSON-serializable data (dicts and lists) and never import a project's
code, read its .env or depend on the current directory. The `kirak modules`,
`kirak providers` and `kirak catalog` commands print the same data; Kirak Studio reads
it through those commands' --json output.

The facts are declared in kirak/catalog/specs/ (modules, providers, core), the
packaged schemas in kirak/schemas/, the bundled *_models.json files and the entry points
of installed provider packages. This package itself stays light: provider registries
import kirak.catalog.specs while Kirak starts, so the assembly code is loaded only
when one of these functions is called.

The Python API of this package is internal to Kirak: not part of the public API
(docs/reference/api-stability.md), so it may change in any release. The public face of
the catalog is the --json output of those commands.
"""
from typing import Any


def installed_catalog(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import installed_catalog as impl
    return impl(*args, **kwargs)


def project_catalog(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import project_catalog as impl
    return impl(*args, **kwargs)


def required_extras(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import required_extras as impl
    return impl(*args, **kwargs)


def env_requirements(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.env import env_requirements as impl
    return impl(*args, **kwargs)


def modules(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import modules as impl
    return impl(*args, **kwargs)


def module(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import module as impl
    return impl(*args, **kwargs)


def providers(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import providers as impl
    return impl(*args, **kwargs)


def provider(*args: Any, **kwargs: Any) -> Any:
    from kirak.catalog.api import provider as impl
    return impl(*args, **kwargs)


__all__ = ["installed_catalog", "project_catalog", "required_extras", "env_requirements", "modules", "module", "providers", "provider"]
