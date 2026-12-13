"""领域端口：由内层定义、外层实现。domain/application 不 import infrastructure。"""
from __future__ import annotations

from typing import Any, AsyncContextManager, Dict, Optional, Protocol

from app.domain.models import Order, PaymentResult


class Transaction(Protocol):
    """一个事务内的原子操作集合。"""

    async def reserve(self, sku: str, qty: int) -> int:
        """扣减库存并返回剩余量；库存不足抛 InsufficientStock。"""

    async def release(self, sku: str, qty: int) -> None:
        """回补库存（支付失败的补偿动作）。"""

    async def insert_order(self, order: Order) -> None: ...

    async def mark_paid(self, order_id: str, payment_ref: str) -> None: ...

    async def mark_failed(self, order_id: str, reason: str) -> None: ...

    async def outbox(self, event_type: str, payload: Dict[str, Any]) -> None: ...


class Store(Protocol):
    """存储端口：只暴露事务工厂与只读查询。"""

    def transaction(self) -> AsyncContextManager[Transaction]: ...

    async def get_order(self, order_id: str) -> Optional[Order]: ...

    async def get_order_by_idempotency(self, key: str) -> Optional[Order]: ...

    async def stock_of(self, sku: str) -> Optional[int]: ...


class PoolGuard(Protocol):
    """连接池闸门：真实池（pg）或应用层模拟（sqlite）。"""

    mode: str

    def acquire(self) -> AsyncContextManager[None]: ...


class PaymentGateway(Protocol):
    async def charge(
        self, order_id: str, amount_cents: int, sku: str, qty: int
    ) -> PaymentResult: ...
