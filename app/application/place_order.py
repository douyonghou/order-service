"""下单用例：校验 → 幂等 → 扣库存 → 支付 → 落单 → 事件。

每一步失败都如实落日志并抛出带 HTTP 语义的领域异常，不静默吞错。
故障注入开关只放大真实机制（慢事务 / 持锁 / 反模式持有连接），不伪造结果。
"""
from __future__ import annotations

import asyncio
import time
from typing import Optional

from app.application.faults import Faults
from app.config import Settings
from app.domain.errors import DomainError, InvalidRequest, PaymentFailed
from app.domain.models import (
    Order, PlaceOrderCommand, PlaceOrderResult, new_order_id,
)
from app.domain.ports import PaymentGateway, PoolGuard, Store
from app.logging_setup import get_logger
from app.observability.metrics import labels

logger = get_logger("order-svc.place_order")


class PlaceOrder:
    def __init__(
        self,
        store: Store,
        guard: PoolGuard,
        payment: PaymentGateway,
        settings: Settings,
        faults: Optional[Faults] = None,
        metrics=None,
    ) -> None:
        self._store = store
        self._guard = guard
        self._payment = payment
        self._settings = settings
        self._faults = faults or Faults()
        self._metrics = metrics

    async def __call__(self, cmd: PlaceOrderCommand) -> PlaceOrderResult:
        self._validate(cmd)
        started = time.perf_counter()
        try:
            result = await self._execute(cmd)
        except DomainError as exc:
            self._observe(started, exc.code)
            raise
        self._observe(started, "duplicate" if result.duplicate else "success")
        return result

    # ---------- 主流程 ----------

    async def _execute(self, cmd: PlaceOrderCommand) -> PlaceOrderResult:
        if cmd.idempotency_key:
            existing: Optional[Order] = await self._store.get_order_by_idempotency(
                cmd.idempotency_key
            )
            if existing is not None:
                logger.info(
                    "event=order_replayed order_id=%s idempotency_key=%s",
                    existing.order_id, cmd.idempotency_key,
                )
                return PlaceOrderResult(order=existing, duplicate=True)

        order = Order(
            order_id=new_order_id(),
            user_id=cmd.user_id,
            sku=cmd.sku,
            qty=cmd.qty,
            amount_cents=cmd.amount_cents,
            idempotency_key=cmd.idempotency_key,
        )

        if self._faults.fail_fast:
            logger.error(
                "event=forced_failure order_id=%s sku=%s fault=fail_fast",
                order.order_id, order.sku,
            )
            raise PaymentFailed("forced failure by fault injection", fault="fail_fast")

        if self._faults.hold_conn_during_payment:
            return await self._run_holding_connection(order)
        return await self._run_two_phase(order)

    async def _run_two_phase(self, order: Order) -> PlaceOrderResult:
        """正确实现：扣库存与落单一个事务，支付不占连接。"""
        async with self._guard.acquire():
            async with self._store.transaction() as tx:
                remaining = await tx.reserve(order.sku, order.qty)
                await self._maybe_slow()
                await tx.insert_order(order)
                await tx.outbox("order.created", {
                    "order_id": order.order_id, "sku": order.sku,
                    "qty": order.qty, "remaining_stock": remaining,
                })
        logger.info(
            "event=order_created order_id=%s sku=%s qty=%s remaining=%s",
            order.order_id, order.sku, order.qty, remaining,
        )

        try:
            payment = await self._payment.charge(
                order.order_id, order.amount_cents, order.sku, order.qty
            )
        except DomainError as exc:
            await self._compensate(order, exc)
            raise

        async with self._guard.acquire():
            async with self._store.transaction() as tx:
                await tx.mark_paid(order.order_id, payment.ref)
                await tx.outbox("order.paid", {
                    "order_id": order.order_id, "payment_ref": payment.ref,
                    "amount_cents": order.amount_cents,
                })
        order.status = "paid"
        order.payment_ref = payment.ref
        logger.info(
            "event=order_paid order_id=%s payment_ref=%s amount_cents=%s",
            order.order_id, payment.ref, order.amount_cents,
        )
        return PlaceOrderResult(order=order, remaining_stock=remaining)

    async def _run_holding_connection(self, order: Order) -> PlaceOrderResult:
        """故意保留的反模式：支付网络调用发生在事务内，连接被网络等待占死。

        这正是真实世界里"连接池打满 → 全站 5xx"的典型成因，可用于复现事故。
        """
        logger.warning(
            "event=antipattern_active order_id=%s detail=payment_inside_transaction",
            order.order_id,
        )
        async with self._guard.acquire():
            async with self._store.transaction() as tx:
                remaining = await tx.reserve(order.sku, order.qty)
                await tx.insert_order(order)
                await tx.outbox("order.created", {
                    "order_id": order.order_id, "sku": order.sku,
                    "qty": order.qty, "remaining_stock": remaining,
                })
                await self._maybe_slow()
                # ↓ 网络等待发生在事务与连接持有期间（反模式）
                payment = await self._payment.charge(
                    order.order_id, order.amount_cents, order.sku, order.qty
                )
                await self._maybe_hold_lock()
                await tx.mark_paid(order.order_id, payment.ref)
                await tx.outbox("order.paid", {
                    "order_id": order.order_id, "payment_ref": payment.ref,
                    "amount_cents": order.amount_cents,
                })
        order.status = "paid"
        order.payment_ref = payment.ref
        logger.info(
            "event=order_paid order_id=%s payment_ref=%s mode=antipattern",
            order.order_id, payment.ref,
        )
        return PlaceOrderResult(order=order, remaining_stock=remaining)

    # ---------- 故障注入辅助 ----------

    async def _maybe_slow(self) -> None:
        """事务内 sleep，模拟慢查询占住连接。"""
        if self._faults.db_slow_ms <= 0:
            return
        logger.warning(
            "event=db_slow_injected sleep_ms=%s", self._faults.db_slow_ms
        )
        await asyncio.sleep(self._faults.db_slow_ms / 1000)

    async def _maybe_hold_lock(self) -> None:
        """提交前继续持锁，制造行锁争用。"""
        if self._faults.lock_hold_ms <= 0:
            return
        logger.warning(
            "event=lock_hold_injected sleep_ms=%s", self._faults.lock_hold_ms
        )
        await asyncio.sleep(self._faults.lock_hold_ms / 1000)

    # ---------- 补偿与统计 ----------

    async def _compensate(self, order: Order, exc: DomainError) -> None:
        """支付失败：回补库存并把订单置为 failed，补偿本身失败也必须留痕。"""
        logger.warning(
            "event=order_compensating order_id=%s reason=%s",
            order.order_id, exc.code,
        )
        try:
            async with self._guard.acquire():
                async with self._store.transaction() as tx:
                    await tx.release(order.sku, order.qty)
                    await tx.mark_failed(order.order_id, exc.code)
                    await tx.outbox("order.failed", {
                        "order_id": order.order_id, "sku": order.sku,
                        "qty": order.qty, "reason": exc.code,
                    })
        except Exception as compensate_error:  # noqa: BLE001 - 补偿失败必须可见
            logger.error(
                "event=compensation_failed order_id=%s reason=%s err=%s: %s",
                order.order_id, exc.code, type(compensate_error).__name__,
                str(compensate_error)[:200],
            )
        order.status = "failed"

    def _observe(self, started: float, outcome: str) -> None:
        if not self._metrics:
            return
        ms = (time.perf_counter() - started) * 1000
        self._metrics.inc("orders_total", labels(outcome=outcome))
        self._metrics.observe_ms("order_place", ms, labels(outcome=outcome))

    @staticmethod
    def _validate(cmd: PlaceOrderCommand) -> None:
        errors = {}
        if not cmd.user_id.strip():
            errors["user_id"] = "required"
        if not cmd.sku.strip():
            errors["sku"] = "required"
        if cmd.qty <= 0:
            errors["qty"] = "must be > 0"
        if cmd.amount_cents < 0:
            errors["amount_cents"] = "must be >= 0"
        if len(cmd.idempotency_key) > 64:
            errors["idempotency_key"] = "max length 64"
        if errors:
            logger.warning("event=invalid_request fields=%s", ",".join(errors))
            raise InvalidRequest("invalid order request", fields=errors)
