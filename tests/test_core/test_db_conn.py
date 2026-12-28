import pytest
from unittest.mock import MagicMock
from contextlib import asynccontextmanager

from kirak.core.utils.db_conn import conn_ctx, txn_ctx


def _fake_kirak():
    conn = MagicMock(name="acquired_conn")
    txn = MagicMock(name="txn_spy")

    @asynccontextmanager
    async def _acquire():
        yield conn

    @asynccontextmanager
    async def _transaction():
        txn.begin()
        yield
        txn.commit()

    conn.transaction = _transaction
    k = MagicMock()
    k.db.acquire = _acquire
    return k, conn, txn


@pytest.mark.asyncio
async def test_conn_ctx_uses_injected_conn():
    k, acquired, _ = _fake_kirak()
    injected = MagicMock(name="injected")
    async with conn_ctx(k, injected) as c:
        assert c is injected


@pytest.mark.asyncio
async def test_conn_ctx_acquires_when_none():
    k, acquired, _ = _fake_kirak()
    async with conn_ctx(k, None) as c:
        assert c is acquired


@pytest.mark.asyncio
async def test_txn_ctx_opens_transaction_when_none():
    k, acquired, txn = _fake_kirak()
    async with txn_ctx(k, None) as c:
        assert c is acquired
    txn.begin.assert_called_once()
    txn.commit.assert_called_once()


@pytest.mark.asyncio
async def test_txn_ctx_yields_injected_without_new_transaction():
    k, acquired, txn = _fake_kirak()
    injected = MagicMock(name="injected")
    async with txn_ctx(k, injected) as c:
        assert c is injected
    txn.begin.assert_not_called()
