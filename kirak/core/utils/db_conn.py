# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Connection / transaction context helpers.

An operation that receives an injected `conn` assumes the caller owns the
transaction: it uses the connection directly and never opens its own
`acquire()` or `transaction()`. This keeps multi-statement work (e.g. a
multi-root GraphQL mutation) inside one transaction without nested
transactions -- which the MySQL driver does not support.
"""
import inspect
import logging
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple

from ..exceptions import TransactionConcurrentUseError, TransactionHookWriteError
from .query_cache import flush_pending_invalidations

SQLITE = "sqlite"

# The CRUD engine's logger (kirak.log).
logger = logging.getLogger("kirak")


@asynccontextmanager
async def conn_ctx(kirak, conn):
    """Yield a DB connection: the injected one, or a freshly acquired one."""
    if conn is not None:
        yield conn
        return
    async with kirak.db.acquire() as acquired:
        yield acquired


@asynccontextmanager
async def txn_ctx(kirak, conn):
    """Yield a DB connection inside a transaction.

    Injected `conn` -> yield as-is (caller owns the transaction).
    No `conn` -> acquire one and wrap it in `conn.transaction()`.
    """
    if conn is not None:
        yield conn
        return
    async with kirak.db.acquire() as acquired:
        async with acquired.transaction():
            yield acquired


def lacks_transactions(dialect) -> bool:
    """True on a database without transactions. A bulk write then sends its
    statements in one batch(), which applies all of them or none; a write checked by a row
    rule carries the check in its own statement (row_check.changed_rows_guard)."""
    return dialect is not None and not dialect.supports_transactions


@dataclass
class _Txn:
    conn: Any
    # SQLite: the transaction holds the database write lock until it ends.
    single_writer: bool
    # on_commit() callbacks, run in order after the commit.
    after_commit: List[Callable[[], Any]] = field(default_factory=list)
    # An operation is running on conn (exclusive_use).
    busy: bool = False


# The transaction() block the current task is in, if any.
_active: ContextVar[Optional[_Txn]] = ContextVar("kirak_active_txn", default=None)
# The hook running while outside_transaction() set a transaction aside: (hook name, transaction).
_set_aside: ContextVar[Optional[Tuple[str, _Txn]]] = ContextVar("kirak_set_aside_txn", default=None)


def active_transaction() -> Optional[_Txn]:
    """The enclosing transaction() block, or None outside one."""
    return _active.get()


def active_connection() -> Any:
    """The connection of the enclosing transaction() block, or None outside one."""
    txn = _active.get()
    return txn.conn if txn is not None else None


@contextmanager
def outside_transaction(hook_name: str):
    """Run a hook outside the enclosing transaction: its own writes and reads use their own
    connection, so a rollback of the transaction does not undo them."""
    txn = _active.get()
    if txn is None:
        yield
        return
    active_token = _active.set(None)
    aside_token = _set_aside.set((hook_name, txn))
    try:
        yield
    finally:
        _set_aside.reset(aside_token)
        _active.reset(active_token)


@contextmanager
def exclusive_use():
    """Hold the enclosing transaction's connection for one operation. Tasks started inside
    a transaction (asyncio.gather) inherit it, and a connection runs one statement at a time:
    a second operation while one runs is refused instead of interleaving on the driver."""
    txn = _active.get()
    if txn is None:
        yield
        return
    if txn.busy:
        raise TransactionConcurrentUseError()
    txn.busy = True
    try:
        yield
    finally:
        txn.busy = False


def check_hook_write() -> None:
    """Fail before a hook's write that would wait for SQLite's write lock: the transaction
    holding it waits for the hook, so the write could only time out."""
    held = _set_aside.get()
    if held is None or not held[1].single_writer:
        return
    raise TransactionHookWriteError(held[0])


@asynccontextmanager
async def transaction(db):
    """Run the model writes called inside the block (kirak.create, update, upsert, delete,
    destroy, restore) in one transaction: CrudEngine passes them this block's connection
    as an injected conn. They all commit when the block ends, or none does when it raises;
    queued cache invalidations run after the commit. Hooks run outside it (outside_transaction):
    a rollback does not undo them. Reads (fetch, search, count, exists) use the block's
    connection too, so they see its uncommitted writes; they skip the query cache. A block
    inside another one joins it. on_commit() callbacks run after the commit. Uniqueness
    is the database's check: on PostgreSQL a duplicate aborts the transaction, so catching
    that ValidationError and writing again in the same block fails too."""
    if _active.get() is not None:
        yield _active.get().conn
        return
    check_hook_write()
    async with db.acquire() as conn:
        txn = _Txn(conn, single_writer=db.dialect.name == SQLITE)
        async with conn.transaction():
            token = _active.set(txn)
            try:
                yield conn
            finally:
                _active.reset(token)
        await flush_pending_invalidations(conn)
    # Reached only after the commit, with the connection back in the pool.
    await _run_after_commit(txn.after_commit)


async def on_commit(fn: Callable[[], Any]) -> None:
    """Run fn (no arguments; sync, async, or returning an awaitable) after the enclosing
    transaction() block commits; dropped if it rolls back. In a hook of a write inside a block,
    that is the block the hook was set aside from, so the hook can act on the committed write.
    Outside a block, run it now."""
    if not callable(fn):
        raise TypeError(f"on_commit() needs a callable, got {fn!r}")
    txn = _active.get()
    if txn is None and _set_aside.get() is not None:
        txn = _set_aside.get()[1]
    if txn is None:
        await _call(fn)
        return
    txn.after_commit.append(fn)


async def _call(fn: Callable[[], Any]) -> None:
    result = fn()
    if inspect.isawaitable(result):
        await result


async def _run_after_commit(callbacks: List[Callable[[], Any]]) -> None:
    """The data is committed: a failing callback is logged, never raised (that would tell
    the caller the opposite), and the rest still run."""
    for fn in callbacks:
        try:
            await _call(fn)
        except Exception:
            logger.exception(f"on_commit callback {getattr(fn, '__name__', fn)!r} failed; the transaction is committed")
