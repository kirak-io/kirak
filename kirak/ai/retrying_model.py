# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Retries one model request when the provider is briefly unavailable.

A provider answers 5xx when it is overloaded ("This model is currently experiencing high
demand", Gemini 503; Anthropic 529) or drops the connection, often for a minute or so. Without
a retry one such answer ends the whole agent run, tools already called included. Only the
failed request is sent again, so no tool runs twice. A 4xx (bad request, auth, quota, rate
limit) is not retried: sending it again gives the same answer.

The wrapped model is resolved on first use, not when the agent is built: an agent built at
import (a Worker's snapshot) must not import the provider's SDK yet.
"""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, AsyncGenerator, Optional

from pydantic_ai.models import Model, infer_model
from pydantic_ai.models.wrapper import WrapperModel

# Seconds to wait before each retry: about 40 s in all, the length of a typical overload burst.
RETRY_DELAYS_S = (2, 5, 10, 25)
# 5xx, and 529 (Anthropic's "overloaded").
_RETRY_STATUS_MIN = 500

_log = logging.getLogger(__name__)


def is_transient(exc: BaseException) -> bool:
    """A provider error that may clear by itself: a 5xx answer, or no answer at all
    (connection refused or reset). A timeout is not retried: the request already waited
    the full request timeout. Nor is a rejection, quota or rate limit the provider reports
    without an HTTP status, matching the 4xx answers they stand for."""
    from pydantic_ai.exceptions import (
        ModelAPIError, ModelHTTPError, ModelQuotaExceededError, ModelRateLimitError,
        ModelRequestRejectedError,
    )

    if isinstance(exc, ModelHTTPError):
        return exc.status_code >= _RETRY_STATUS_MIN
    if isinstance(exc, (ModelRequestRejectedError, ModelQuotaExceededError, ModelRateLimitError)):
        return False
    if isinstance(exc, ModelAPIError):
        from .provider import _caused_by_timeout
        return not _caused_by_timeout(exc)
    return False


class RetryingModel(WrapperModel):
    """A model whose requests are retried on transient provider errors (RETRY_DELAYS_S)."""

    def __init__(self, model: Any, delays: tuple = RETRY_DELAYS_S):
        Model.__init__(self)
        self._target = model
        self._resolved: Optional[Model] = None
        self._delays = tuple(delays)

    @property
    def wrapped(self) -> Model:  # type: ignore[override]
        if self._resolved is None:
            self._resolved = infer_model(self._target)
        return self._resolved

    async def _pause(self, exc: BaseException, attempt: int) -> bool:
        """Waits before the next attempt; False when exc is not retried or none is left."""
        if attempt >= len(self._delays) or not is_transient(exc):
            return False
        delay = self._delays[attempt]
        _log.warning("AI provider request failed (%s); retry %d of %d in %ss",
                     type(exc).__name__, attempt + 1, len(self._delays), delay)
        await asyncio.sleep(delay)
        return True

    async def request(self, messages, model_settings, model_request_parameters):
        attempt = 0
        while True:
            try:
                return await self.wrapped.request(messages, model_settings, model_request_parameters)
            except Exception as exc:
                if not await self._pause(exc, attempt):
                    raise
                attempt += 1

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters,
                             run_context=None) -> AsyncGenerator:
        # Retried only while opening the stream: once events have reached the caller, a new
        # request would repeat them.
        attempt = 0
        while True:
            stack = AsyncExitStack()
            try:
                stream = await stack.enter_async_context(self.wrapped.request_stream(
                    messages, model_settings, model_request_parameters, run_context))
            except Exception as exc:
                await stack.aclose()
                if not await self._pause(exc, attempt):
                    raise
                attempt += 1
                continue
            async with stack:
                yield stream
            return


def with_retries(model: Any) -> Any:
    """model (a "provider:name" string or a Model) whose requests are retried; None stays None
    (the caller's error for a missing model is kept)."""
    if model is None or isinstance(model, RetryingModel):
        return model
    return RetryingModel(model)
