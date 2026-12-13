"""Store 端口实现：SQLAlchemy Core + 事务边界，SQLite/Postgres 通用。"""
from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import TimeoutError as PoolCheckoutTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.domain.errors import InsufficientStock, InventoryNotFound, PoolTimeout
from app.domain.models import Order, utcnow_iso
from app.infrastructure.db import inventory, orders, outbox
from app.logging_setup import get_logger

logger = get_logger("order-svc.db")


class SqlTransaction:
    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    async def reserve(self, sku: str, qty: int) -> int:
        result = await self._conn.execute(
            update(inventory)
            .where(inventory.c.sku == sku, inventory.c.qty >= qty)
            .values(qty=inventory.c.qty - qty, reserved=inventory.c.reserved + qty)
            .returning(inventory.c.qty)
        )
        row = result.first()
        if row is not None:
            return int(row[0])

        current = (
            await self._conn.execute(
                select(inventory.c.qty).where(inventory.c.sku == sku)
            )
        ).first()
        if current is None:
            raise InventoryNotFound(f"sku not found: {sku}", sku=sku)
        raise InsufficientStock(
            f"stock not enough for {sku}", sku=sku, requested=qty,
            available=int(current[0]),
        )

    async def release(self, sku: str, qty: int) -> None:
        await self._conn.execute(
            update(inventory)
            .where(inventory.c.sku == sku)
            .values(qty=inventory.c.qty + qty, reserved=inventory.c.reserved - qty)
        )

    async def insert_order(self, order: Order) -> None:
        await self._conn.execute(orders.insert().values(**order.__dict__))

    async def mark_paid(self, order_id: str, payment_ref: str) -> None:
        await self._conn.execute(
            update(orders)
            .where(orders.c.order_id == order_id)
            .values(status="paid", payment_ref=payment_ref, updated_at=utcnow_iso())
        )

    async def mark_failed(self, order_id: str, reason: str) -> None:
        await self._conn.execute(
            update(orders)
            .where(orders.c.order_id == order_id)
            .values(status="failed", fail_reason=reason[:255], updated_at=utcnow_iso())
        )

    async def outbox(self, event_type: str, payload: Dict[str, Any]) -> None:
        await self._conn.execute(
            outbox.insert().values(
                event_type=event_type,
                payload=json.dumps(payload, ensure_ascii=False),
                created_at=utcnow_iso(),
            )
        )


def _row_to_order(row: Any) -> Order:
    m = row._mapping
    return Order(
        order_id=m["order_id"], user_id=m["user_id"], sku=m["sku"], qty=m["qty"],
        amount_cents=m["amount_cents"], status=m["status"],
        idempotency_key=m["idempotency_key"], payment_ref=m["payment_ref"],
        fail_reason=m["fail_reason"], created_at=m["created_at"],
        updated_at=m["updated_at"],
    )


class SqlStore:
    def __init__(self, engine: AsyncEngine, mode: str = "sqlite", metrics=None,
                 pool_limit: int = 0, pool_timeout: float = 0.0) -> None:
        self._engine = engine
        self._mode = mode
        self._metrics = metrics
        self._pool_limit = pool_limit
        self._pool_timeout = pool_timeout

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[SqlTransaction]:
        """取连接的池等待超时在这里归一到领域异常。

        Postgres 下这是 SQLAlchemy 真实池抛的 TimeoutError；sqlite 走信号量闸门，
        不会走到这里。两种模式共用同一个对外语义：429 + db_pool_timeout。
        """
        conn_ctx = self._engine.begin()
        try:
            conn = await conn_ctx.__aenter__()
        except PoolCheckoutTimeout as exc:
            if self._metrics:
                self._metrics.inc("db_pool_timeouts_total", (("mode", self._mode),))
            logger.error(
                "event=db_pool_timeout mode=%s limit=%s wait_timeout=%ss cause=%s",
                self._mode, self._pool_limit, self._pool_timeout,
                str(exc).strip().splitlines()[0][:120],
            )
            raise PoolTimeout(
                f"connection pool exhausted after {self._pool_timeout}s",
                mode=self._mode, limit=self._pool_limit,
            ) from exc
        try:
            yield SqlTransaction(conn)
        except BaseException:
            await conn_ctx.__aexit__(*sys.exc_info())
            raise
        else:
            await conn_ctx.__aexit__(None, None, None)

    async def get_order(self, order_id: str) -> Optional[Order]:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(orders).where(orders.c.order_id == order_id)
                )
            ).first()
        return _row_to_order(row) if row else None

    async def get_order_by_idempotency(self, key: str) -> Optional[Order]:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(orders).where(orders.c.idempotency_key == key)
                )
            ).first()
        return _row_to_order(row) if row else None

    async def stock_of(self, sku: str) -> Optional[int]:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(inventory.c.qty).where(inventory.c.sku == sku)
                )
            ).first()
        return int(row[0]) if row else None

    async def outbox_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(outbox).order_by(outbox.c.id.desc()).limit(limit)
                )
            ).fetchall()
        return [
            {
                "id": r._mapping["id"], "event_type": r._mapping["event_type"],
                "payload": json.loads(r._mapping["payload"]),
                "created_at": r._mapping["created_at"],
            }
            for r in rows
        ]
