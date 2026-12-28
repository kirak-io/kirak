# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The provider's own rate limits, as its answers report them. Each response's headers (named by the profile's
`rate_limit` section, one limit or several, such as OpenAI's requests and tokens) update the last known remaining,
limit and reset of the connection (or of the instance, when the profile says the limit is per integration). A call
is held until the reset, up to a short wait, when any limit is spent, and refused beyond it; a 429 on an idempotent
call is retried after Retry-After. This mirrors the provider; it is not Kirak's own limiter.
The budget a JSON body reports (rate_limit.body, such as GraphQL complexity) is read the same way.

Each process keeps what it saw. With KIRAK_REDIS_URL set the workers also share it: before a call the shared state
is read, and after one it is written when it matters to the others (a limit spent or low, a new window, a limit
seen for the first time), so one worker that sees a limit run out stops the rest."""
import asyncio
import email.utils
import json
import logging
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from kirak.core.exceptions import KirakException
from kirak.core.utils.redis_client import get_redis_client
from kirak.core.utils.redis_keys import redis_key
from kirak.integrations.tokens import dotted

MAX_HOLD_SECONDS = 10.0
RETRY_CAP_SECONDS = 60.0
RETRY_ATTEMPTS = 3
LOW_WATER_FRACTION = 0.10
IDEMPOTENT = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS", "TRACE"})
EPOCH_THRESHOLD = 1_000_000_000  # a reset header above this is an epoch time, below it a count of seconds
# A Go-style duration, as OpenAI sends it: 6m0s, 1h2m3.5s, 120ms.
DURATION = re.compile(r"(?:(\d+(?:\.\d+)?)(h|ms|m|s))+")
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(h|ms|m|s)")
DURATION_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
DEFAULT_STATUS = (429,)
RATE_LIMITED = "INTEGRATION_RATE_LIMITED"
DEFAULT_LIMIT = "default"  # the name of a limit given by the section's own headers
BODY_LIMIT = "body"  # the budget rate_limit.body reads from the response's JSON
BUCKET_PREFIX = "bucket:"  # a limit named by a route bucket (Discord), counted apart from the others
ROUTE_ID = re.compile(r"/\d+(?=/|$)")
HEADER_FIELDS = ("remaining", "limit", "used", "reset", "reset_epoch")
# A header value is cut to this length before a profile's pattern reads it.
MAX_PATTERN_INPUT = 512
SHARED_KEY = "intq"
SHARED_TTL_CAP_SECONDS = 3600  # a limit with no reset header is forgotten after an hour

_logger = logging.getLogger("kirak.integrations")


@dataclass
class Quota:
    remaining: Optional[int] = None
    limit: Optional[int] = None
    reset_at: Optional[float] = None  # epoch seconds
    warned_for_reset: Optional[float] = None


def _section(provider: Any) -> Dict[str, Any]:
    return provider.effective.get("rate_limit") or {}


def limit_specs(provider: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """(name, spec) of each limit the profile names: its `limits`, or the section's own headers as one, and the body's
    budget when rate_limit.body is set."""
    section = _section(provider)
    specs = []
    if section.get("limits"):
        specs = [(spec["name"], spec) for spec in section["limits"]]
    elif any(section.get(field) for field in HEADER_FIELDS):
        specs = [(DEFAULT_LIMIT, section)]
    if section.get("body"):
        specs.append((BODY_LIMIT, section["body"]))
    return specs


def scope_key(provider: Any, connection_id: Any) -> Any:
    """The counter a limit belongs to: the connection's, or the whole instance's when the profile says so."""
    per_connection = _section(provider).get("scope", "connection") == "connection"
    return connection_id if per_connection else None


def quotas_of(provider: Any, connection_id: Any) -> Dict[str, Quota]:
    """What this process last saw of each limit, by name."""
    return provider.quotas.get(scope_key(provider, connection_id)) or {}


def _fraction_left(quota: Quota) -> float:
    if quota.remaining is None:
        return 1.0
    return quota.remaining / quota.limit if quota.limit else (0.0 if quota.remaining <= 0 else 1.0)


def quota_of(provider: Any, connection_id: Any) -> Optional[Quota]:
    """The most constrained limit this process knows of (the one with the least left), or None."""
    known = quotas_of(provider, connection_id)
    return min(known.values(), key=_fraction_left) if known else None


def _int(value: Optional[str]) -> Optional[int]:
    try:
        return int(float(value)) if value is not None else None
    except ValueError:
        return None


def _header_value(response: httpx.Response, source: Any) -> Optional[str]:
    """The text a rate_limit field reads: a header's whole value, or with {"header", "pattern"} the pattern's first
    capture group (its whole match when it has none) in that value, such as "\\d+/(\\d+)" for the limit in
    Shopify's "32/40". None when the header is missing or the pattern does not match."""
    if not source:
        return None
    if isinstance(source, str):
        return response.headers.get(source)
    value = response.headers.get(source.get("header") or "")
    pattern = _pattern(source.get("pattern") or "")
    if value is None or pattern is None:
        return None
    match = pattern.search(value[:MAX_PATTERN_INPUT])
    if match is None:
        return None
    return match.group(1) if pattern.groups else match.group(0)


@lru_cache(maxsize=256)
def _pattern(text: str) -> Optional["re.Pattern[str]"]:
    """A profile's pattern, compiled once. One that does not compile reads nothing, and says so once."""
    try:
        return re.compile(text)
    except re.error as exc:
        _logger.warning("[INTEGRATIONS] rate_limit pattern %r does not compile (%s); it reads nothing", text, exc)
        return None


def _reset_at(value: Optional[str]) -> Optional[float]:
    """A `reset` header as epoch seconds: a number (seconds from now, or an epoch time when above
    EPOCH_THRESHOLD), a duration (6m0s, 120ms), an HTTP date or an ISO 8601 time. None when unreadable."""
    if value is None:
        return None
    value = value.strip()
    number = _int(value)
    if number is not None:
        return float(number) if number > EPOCH_THRESHOLD else time.time() + number
    if DURATION.fullmatch(value):
        seconds = sum(float(amount) * DURATION_UNITS[unit] for amount, unit in DURATION_PART.findall(value))
        return time.time() + seconds
    return _date_epoch(value)


def _date_epoch(value: str) -> Optional[float]:
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _reset_epoch(response: httpx.Response, spec: Dict[str, Any]) -> Optional[float]:
    if spec.get("reset_epoch"):
        epoch = _int(_header_value(response, spec["reset_epoch"]))
        if epoch is not None:
            return float(epoch)
    if spec.get("reset"):
        return _reset_at(_header_value(response, spec["reset"]))
    return None


def _read(spec: Dict[str, Any], response: httpx.Response) -> Tuple[Optional[int], Optional[int], Optional[float]]:
    """(remaining, limit, reset_at) of one limit, from the response's headers. Without a remaining value, the
    limit less the calls used (Shopify and Salesforce send only those)."""
    remaining = _int(_header_value(response, spec.get("remaining")))
    limit = _int(_header_value(response, spec.get("limit")))
    if remaining is None and limit is not None:
        used = _int(_header_value(response, spec.get("used")))
        if used is not None:
            remaining = max(limit - used, 0)
    return remaining, limit, _reset_epoch(response, spec)


def _body_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _text(fields: Dict[str, Any], key: Optional[str]) -> Optional[str]:
    value = fields.get(key) if key else None
    return None if value is None else str(value)


def _read_body(spec: Dict[str, Any], response: httpx.Response) -> Tuple[Optional[int], Optional[int], Optional[float]]:
    """(remaining, limit, reset_at) of the budget at rate_limit.body's path in the response's JSON. The body must be
    read already (after_response does it)."""
    fields = dotted(_body_json(response), spec["path"])
    if not isinstance(fields, dict):
        return None, None, None
    remaining = _int(_text(fields, spec.get("remaining")))
    limit = _int(_text(fields, spec.get("limit")))
    return remaining, limit, _reset_at(_text(fields, spec.get("reset")))


def _worth_sharing(before: Optional[Quota], after: Quota) -> bool:
    """Whether the other workers need to hear of this limit: first seen, a new window, or spent or low."""
    if before is None or before.reset_at != after.reset_at:
        return True
    return after.remaining is not None and (after.remaining <= 0 or (
        bool(after.limit) and after.remaining <= after.limit * LOW_WATER_FRACTION))


def route_of(path: str) -> str:
    """The route a call counts against: its path with the numeric ids replaced. A route bucket is shared by the calls
    of one route, whatever the ids, so this is the key a bucket is learned under."""
    return ROUTE_ID.sub("/{id}", path)


def _bucket_of(provider: Any, response: httpx.Response) -> Optional[str]:
    """The limit name of the route bucket a response names (the profile's rate_limit.bucket header), or None."""
    header = _section(provider).get("bucket")
    value = response.headers.get(header) if header else None
    return f"{BUCKET_PREFIX}{value}" if value else None


def observe(provider: Any, connection_id: Any, response: httpx.Response, path: str) -> bool:
    """Record what a response says about each limit; True when the change is worth sharing. A response with none of
    the profile's headers changes nothing. With rate_limit.bucket, the limits are the bucket's: the route is learned
    as counting against it."""
    specs = limit_specs(provider)
    if not specs:
        return False
    key = scope_key(provider, connection_id)
    known = dict(provider.quotas.get(key) or {})
    bucket = _bucket_of(provider, response)
    if bucket:
        provider.route_buckets[(key, route_of(path))] = bucket
    share = False
    for name, spec in specs:
        read = _read_body if name == BODY_LIMIT else _read
        remaining, limit, reset_at = read(spec, response)
        if remaining is None and limit is None and reset_at is None:
            continue
        slot = bucket or name
        previous = known.get(slot)
        base = previous or Quota()
        known[slot] = Quota(
            remaining=remaining if remaining is not None else base.remaining,
            limit=limit if limit is not None else base.limit,
            reset_at=reset_at if reset_at is not None else base.reset_at,
            warned_for_reset=base.warned_for_reset,
        )
        share = share or _worth_sharing(previous, known[slot])
    provider.quotas[key] = known
    return share


def _low_water(provider: Any, connection_id: Any) -> None:
    """One warning per limit and window when the remaining calls fall under 10% of the limit, so a quota running out
    shows before the provider refuses."""
    for name, quota in quotas_of(provider, connection_id).items():
        if quota.remaining is None or not quota.limit:
            continue
        if quota.remaining > quota.limit * LOW_WATER_FRACTION or quota.warned_for_reset == quota.reset_at:
            continue
        quota.warned_for_reset = quota.reset_at
        unit = "calls on this route" if name.startswith(BUCKET_PREFIX) else (
            "calls" if name == DEFAULT_LIMIT else "budget units" if name == BODY_LIMIT else name)
        _logger.warning("integration %s: %d of %d %s left in this window", provider.name, quota.remaining,
                        quota.limit, unit)


def _shared_key(provider: Any, connection_id: Any) -> str:
    scope = scope_key(provider, connection_id)
    return redis_key(SHARED_KEY, provider.name, "app" if scope is None else scope)


async def _redis() -> Any:
    """The shared Redis client, or None without KIRAK_REDIS_URL or when it cannot be reached (this process then
    goes on with what it saw itself)."""
    try:
        return await get_redis_client()
    except Exception as exc:
        _logger.warning("integrations quota: Redis unavailable, using this process's view (%s)", type(exc).__name__)
        return None


def _as_quota(value: Any) -> Optional[Quota]:
    if not isinstance(value, dict):
        return None
    return Quota(remaining=value.get("remaining"), limit=value.get("limit"), reset_at=value.get("reset_at"))


async def _load_shared(provider: Any, connection_id: Any) -> Dict[str, Quota]:
    client = await _redis()
    if client is None:
        return {}
    try:
        raw = await client.get(_shared_key(provider, connection_id))
    except Exception as exc:
        _logger.warning("integrations quota: Redis read failed (%s)", type(exc).__name__)
        return {}
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    found = {name: _as_quota(value) for name, value in data.items()} if isinstance(data, dict) else {}
    return {name: quota for name, quota in found.items() if quota is not None}


async def _save_shared(provider: Any, connection_id: Any) -> None:
    client = await _redis()
    known = quotas_of(provider, connection_id)
    if client is None or not known:
        return
    resets = [quota.reset_at for quota in known.values() if quota.reset_at]
    ttl = int(max(resets) - time.time()) + 1 if resets else SHARED_TTL_CAP_SECONDS
    ttl = max(1, min(ttl, SHARED_TTL_CAP_SECONDS))
    data = {name: {"remaining": q.remaining, "limit": q.limit, "reset_at": q.reset_at} for name, q in known.items()}
    try:
        await client.set(_shared_key(provider, connection_id), json.dumps(data), ex=ttl)
    except Exception as exc:
        _logger.warning("integrations quota: Redis write failed (%s)", type(exc).__name__)


def _newer(mine: Optional[Quota], theirs: Optional[Quota]) -> Optional[Quota]:
    """Of two views of one limit: the later window, or in the same window the one with less left."""
    if mine is None or theirs is None:
        return mine or theirs
    if (theirs.reset_at or 0) != (mine.reset_at or 0):
        return theirs if (theirs.reset_at or 0) > (mine.reset_at or 0) else mine
    if theirs.remaining is not None and (mine.remaining is None or theirs.remaining < mine.remaining):
        return theirs
    return mine


async def hold(provider: Any, connection_id: Any, path: str) -> None:
    """Before a call: when any limit is spent and resets soon, wait for the latest such reset (at most
    MAX_HOLD_SECONDS); otherwise refuse without sending, with INTEGRATION_RATE_LIMITED and the time it resets.
    With rate_limit.bucket, only the bucket the route is known to count against can hold it: a route not seen yet
    is sent, and a spent bucket never holds another route."""
    if not limit_specs(provider):
        return
    mine = quotas_of(provider, connection_id)
    theirs = await _load_shared(provider, connection_id)
    now = time.time()
    resets = []
    if _section(provider).get("bucket"):
        bucket = provider.route_buckets.get((scope_key(provider, connection_id), route_of(path)))
        names = {bucket} if bucket else set()
    else:
        names = set(mine) | set(theirs)
    for name in names:
        quota = _newer(mine.get(name), theirs.get(name))
        if quota is None or quota.remaining is None or quota.remaining > 0 or quota.reset_at is None:
            continue
        if quota.reset_at > now:
            resets.append(quota.reset_at)
    if not resets:
        return
    reset_at = max(resets)
    wait = reset_at - now
    if wait > MAX_HOLD_SECONDS:
        retry_at = datetime.fromtimestamp(reset_at, timezone.utc).isoformat()
        raise KirakException("The provider's rate limit is reached; try again after the reset",
                             code=RATE_LIMITED, status_code=429, details={"retry_at": retry_at})
    await asyncio.sleep(wait)


def retry_seconds(response: httpx.Response) -> Optional[float]:
    """Retry-After in seconds (a count), capped. A date is not read: the call is then not retried."""
    seconds = _int(response.headers.get("Retry-After"))
    if seconds is None or seconds < 0:
        return None
    return min(float(seconds), RETRY_CAP_SECONDS)


def should_retry(provider: Any, method: str, response: httpx.Response, attempts: int) -> Optional[float]:
    """The seconds to wait before the retry of a refused call, or None when it is not retried."""
    statuses = _section(provider).get("status") or DEFAULT_STATUS
    if response.status_code not in statuses or method.upper() not in IDEMPOTENT or attempts >= RETRY_ATTEMPTS:
        return None
    return retry_seconds(response) or 0.0


async def after_response(provider: Any, connection_id: Any, response: httpx.Response, path: str) -> None:
    if _section(provider).get("body"):
        await response.aread()
    if observe(provider, connection_id, response, path):
        await _save_shared(provider, connection_id)
    _low_water(provider, connection_id)
