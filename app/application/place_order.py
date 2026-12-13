"""下单用例：校验 → 幂等 → 扣库存 → 支付 → 落单 → 事件。

每一步的失败都如实落日志并抛出带 HTTP 语义的领域异常，不做静默吞错。
"""
from __future__ import annotations

from typing import Optional

from app.config import Settings
from app.domain.errors import DomainError, InvalidRequest, PaymentTimeout
from app.domain.models import (
    Order, PlaceOrderCommand, PlaceOrderResult, new_order_id,
)
from app.domain.ports import PaymentGateway, PoolGuard, Store
from app.logging_setup import get_logger

logger = get_logger("order-svc.place_order")


class PlaceOrder:
    def __init__(
        self,
        store: Store,
        guard: PoolGuard,
        payment: PaymentGateway,
        settings: Settings,
    ) -> None:
        self._store = store
        self._guard = guard
        self._payment = payment
        self._settings = settings

    async def __call__(self, cmd: PlaceOrderCommand) -> PlaceOrderResult:
        self._validate(cmd)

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

        # 1) 扣库存并落单（同一事务，扣减与订单原子一致）
        async with self._guard.acquire():
            async with self._store.transaction() as tx:
                remaining = await tx.reserve(cmd.sku, cmd.qty)
                await tx.insert_order(order)
                await tx.outbox("order.created", {
                    "order_id": order.order_id, "sku": order.sku,
                    "qty": order.qty, "remaining_stock": remaining,
                })
        logger.info(
            "event=order_created order_id=%s sku=%s qty=%s remaining=%s",
            order.order_id, order.sku, order.qty, remaining,
        )

        # 2) 支付（不占用数据库连接，避免把网络等待算进池占用）
        try:
            payment = await self._payment.charge(
                order.order_id, order.amount_cents, order.sku, order.qty
            )
        except DomainError as exc:
            await self._compensate(order, exc)
            raise

        # 3) 支付成功落状态与事件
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
            if isinstance(exc, PaymentTimeout):
                raise
        order.status = "failed"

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
