"""数据库装配：引擎、表结构、种子数据、健康检查。

SQLite 与 Postgres 共用同一套 Core 表定义，只换 URL 与池参数。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import (
    Column, Integer, MetaData, String, Table, Text, event, select, text,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import Settings
from app.domain.errors import PoolTimeout
from app.logging_setup import get_logger

logger = get_logger("order-svc.db")

metadata = MetaData()

inventory = Table(
    "inventory", metadata,
    Column("sku", String(32), primary_key=True),
    Column("qty", Integer, nullable=False),
    Column("reserved", Integer, nullable=False, default=0),
)

orders = Table(
    "orders", metadata,
    Column("order_id", String(32), primary_key=True),
    Column("user_id", String(64), nullable=False),
    Column("sku", String(32), nullable=False),
    Column("qty", Integer, nullable=False),
    Column("amount_cents", Integer, nullable=False, default=0),
    Column("status", String(16), nullable=False),
    Column("idempotency_key", String(64), nullable=False, default=""),
    Column("payment_ref", String(64), nullable=False, default=""),
    Column("fail_reason", String(255), nullable=False, default=""),
    Column("created_at", String(32), nullable=False),
    Column("updated_at", String(32), nullable=False),
)

outbox = Table(
    "outbox", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_type", String(64), nullable=False),
    Column("payload", Text, nullable=False),
    Column("created_at", String(32), nullable=False),
)


def create_engine(settings: Settings) -> AsyncEngine:
    kwargs = {"echo": settings.db_echo, "future": True}
    if settings.backend == "postgres":
        # 真实池：pool_size + max_overflow 打满后按 pool_timeout 抛 TimeoutError
        kwargs.update(
            pool_size=settings.pool_size,
            max_overflow=settings.max_overflow,
            pool_timeout=settings.pool_timeout,
            pool_pre_ping=True,
        )
    else:
        # sqlite：全局写锁。connect_args 的 timeout 不一定生效，
        # 真正起作用的是每条连接上的 PRAGMA busy_timeout（见下方事件监听）
        kwargs["connect_args"] = {"timeout": 5}
    engine = create_async_engine(settings.db_url, **kwargs)
    if settings.backend == "sqlite":
        # 每条连接都设 busy_timeout，避免并发写直接抛 "database is locked"
        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA busy_timeout=8000")
            cursor.close()
    logger.info(
        "event=engine_ready backend=%s pool_mode=%s pool_size=%s max_overflow=%s pool_timeout=%ss",
        settings.backend, settings.pool_mode, settings.pool_size,
        settings.max_overflow, settings.pool_timeout,
    )
    return engine


async def init_schema(engine: AsyncEngine, settings: Settings) -> None:
    async with engine.begin() as conn:
        if settings.backend == "sqlite":
            # WAL：允许读与读并发，写仍然串行（SQLite 的真实上限）
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(metadata.create_all)
        for sku, qty in settings.seed_stock.items():
            exists = (
                await conn.execute(select(inventory.c.sku).where(inventory.c.sku == sku))
            ).first()
            if exists is None:
                await conn.execute(
                    inventory.insert().values(sku=sku, qty=qty, reserved=0)
                )
                logger.info("event=seed_sku sku=%s qty=%s", sku, qty)


async def health_check(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


class _SemaphoreGuard:
    """SQLite 没有真实连接池，用信号量复现"池等不到连接"的效果。

    日志里明确标注 mode=simulated，避免把模拟当真实。
    """

    mode = "simulated"

    def __init__(self, limit: int, timeout: float, metrics=None) -> None:
        self._sem = asyncio.Semaphore(max(1, limit))
        self._timeout = timeout
        self._limit = max(1, limit)
        self._metrics = metrics

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self._timeout)
        except asyncio.TimeoutError:
            if self._metrics:
                self._metrics.inc(
                    "db_pool_timeouts_total", (("mode", "simulated"),)
                )
            logger.error(
                "event=db_pool_timeout mode=simulated limit=%s wait_timeout=%ss",
                self._limit, self._timeout,
            )
            raise PoolTimeout(
                f"connection pool exhausted after {self._timeout}s",
                mode="simulated", limit=self._limit,
            ) from None
        if self._metrics:
            self._metrics.gauge_inc(
                "db_pool_inflight", (("mode", "simulated"),), 1.0
            )
        try:
            yield
        finally:
            if self._metrics:
                self._metrics.gauge_inc(
                    "db_pool_inflight", (("mode", "simulated"),), -1.0
                )
            self._sem.release()


class _PassThroughGuard:
    """Postgres 模式：池由 SQLAlchemy 真实约束，这里只做透传与统计。"""

    mode = "real"

    def __init__(self, metrics=None) -> None:
        self._metrics = metrics

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        if self._metrics:
            self._metrics.gauge_inc("db_pool_inflight", (("mode", "real"),), 1.0)
        try:
            yield
        finally:
            if self._metrics:
                self._metrics.gauge_inc("db_pool_inflight", (("mode", "real"),), -1.0)


def make_guard(settings: Settings, metrics=None):
    if settings.backend == "postgres":
        return _PassThroughGuard(metrics)
    return _SemaphoreGuard(
        settings.pool_size + settings.max_overflow, settings.pool_timeout, metrics
    )
