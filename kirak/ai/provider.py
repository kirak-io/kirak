# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Provider error mapping for the AI module.

pydantic-ai raises provider failures as ModelHTTPError (an HTTP error status, with
the raw response body in its message -- which can echo the API key) and ModelAPIError
(a timeout or unreachable provider). to_kirak_error() maps these to the Kirak envelope
without ever returning the raw body, and install_hint_for_import_error() rewrites a
missing-provider ImportError to name the Kirak extra instead of pydantic-ai's internal
package.
"""

import logging
import re
from typing import Optional

from ..core.exceptions import KirakException
from ..core.redact import redact_text
from .exceptions import AITimeoutError

_PROVIDER_BODY_LOG_MAX_CHARS = 500
# pydantic-ai's missing-extra ImportError names its own package, e.g.
# 'pip install "pydantic-ai-slim[anthropic]"'. Pull out the extra ("anthropic").
_SLIM_EXTRA_PATTERN = re.compile(r"pydantic-ai-slim\[([a-z0-9_-]+)\]")

_log = logging.getLogger(__name__)


def to_kirak_error(
    exc: BaseException, model_name: str, logger: logging.Logger = _log
) -> Optional[KirakException]:
    """Map a pydantic-ai provider exception to a Kirak envelope, or None if exc is
    not a provider error (the caller handles it).

    The client message is built from the status and model only. The provider's raw
    body can echo the API key, so it is logged (redacted) and never returned.
    """
    from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

    if isinstance(exc, ModelHTTPError):
        status = exc.status_code
        logger.warning(
            "AI provider error: model=%s status=%s body=%s",
            model_name, status, redact_text(str(exc.body))[:_PROVIDER_BODY_LOG_MAX_CHARS],
        )
        if status == 429:
            retry_after = (exc.headers or {}).get("retry-after")
            return KirakException(
                f"The model provider is rate limiting requests for model '{model_name}'. "
                "Retry after a short delay.",
                code="AI_RATE_LIMITED", status_code=429,
                details={"retry_after": retry_after} if retry_after else None,
            )
        # A provider 401/403 means Kirak's own provider key is bad -- a server-side
        # misconfiguration, not the caller's auth -- so it maps to 502, not 401.
        return KirakException(
            f"The model provider returned an error (HTTP {status}) for model '{model_name}'.",
            code="AI_PROVIDER_ERROR", status_code=502,
        )

    if isinstance(exc, ModelAPIError):
        if _caused_by_timeout(exc):
            logger.warning("AI provider timeout: model=%s", model_name)
            return AITimeoutError(
                f"The model provider did not respond in time for model '{model_name}'."
            )
        logger.warning(
            "AI provider unavailable: model=%s error=%s",
            model_name, redact_text(str(exc))[:_PROVIDER_BODY_LOG_MAX_CHARS],
        )
        return KirakException(
            f"The model provider is unavailable for model '{model_name}'.",
            code="AI_PROVIDER_UNAVAILABLE", status_code=502,
        )

    return None


def _caused_by_timeout(exc: BaseException) -> bool:
    """True if a read/connect timeout is anywhere in the exception's cause chain.

    Provider SDKs raise their own APITimeoutError wrapping httpx.TimeoutException;
    pydantic-ai re-raises it as ModelAPIError 'from' that cause, so the timeout is
    reachable via __cause__/__context__.
    """
    import httpx

    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.TimeoutException, TimeoutError)):
            return True
        if type(current).__name__ in ("APITimeoutError", "Timeout"):
            return True
        current = current.__cause__ or current.__context__
    return False


def install_hint_for_import_error(exc: ImportError) -> Optional[str]:
    """Rewrite a missing-provider ImportError to name the Kirak extra, or None if the
    error is not a pydantic-ai missing-extra error.

    pydantic-ai says `pip install "pydantic-ai-slim[anthropic]"`; Kirak users install
    `kirak[ai-anthropic]`.
    """
    match = _SLIM_EXTRA_PATTERN.search(str(exc))
    if match is None:
        return None
    provider = match.group(1)
    return (
        f"The '{provider}' AI provider is not installed. "
        f'Install it with: pip install "kirak[ai-{provider}]".'
    )
