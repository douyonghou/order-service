"""下单用例单测：用内存假实现，不需要数据库和网络。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import pytest

from app.application.place_order import PlaceOrder
from app.config import Settings
from app.domain.errors import InsufficientStock, InvalidRequest, PaymentTimeout
from app.domain.models import Order, PaymentResult, PlaceOrderCommand


class FakeTx:
    def __init__(self, state: Dict[str, Any]) -> None:
        self.state = state

    async def reserve(self, sku: str, qty: int) -> int:
        stock = self.state["stock"]
        if stock.get(sku, 0) < qty:
            raise InsufficientStock("no stock", sku=sku, available=stock.get(sku, 0))
        stock[sku] -= qty
        return stock[sku]

    async def release(self, sku: str, qty: int) -> None:
        self.state["stock"][sku] = self.state["stock"].get(sku, 0) + qty

    async def insert_order(self, order: Order) -> None:
        self.state["orders"][order.order_id] = order

    async def mark_paid(self, order_id: str, payment_ref: str) -> None:
        self.state["orders"][order_id].status = "paid"
        self.state["orders"][order_id].payment_ref = payment_ref

    async def mark_failed(self, order_id: str, reason: str) -> None:
        self.state["orders"][order_id].status = "failed"
        self.state["orders"][order_id].fail_reason = reason

    async def outbox(self, event_type: str, payload: Dict[str, Any]) -> None:
        self.state["events"].append({"type": event_type, "payload": payload})


class FakeStore:
    def __init__(self, stock: Optional[Dict[str, int]] = None) -> None:
        self.state: Dict[str, Any] = {
            "stock": dict(stock or {"SKU-1": 5}),
            "orders": {},
            "events": [],
        }

    @asynccontextmanager
    async def transaction(self):
        yield FakeTx(self.state)

    async def get_order(self, order_id: str) -> Optional[Order]:
        return self.state["orders"].get(order_id)

    async def get_order_by_idempotency(self, key: str) -> Optional[Order]:
        for order in self.state["orders"].values():
            if order.idempotency_key == key:
                return order
        return None

    async def stock_of(self, sku: str) -> Optional[int]:
        return self.state["stock"].get(sku)


class FakeGuard:
    mode = "simulated"

    @asynccontextmanager
    async def acquire(self):
        yield


class OkPayment:
    def __init__(self) -> None:
        self.calls: List[str] = []

    async def charge(self, order_id: str, amount_cents: int, sku: str, qty: int) -> PaymentResult:
        self.calls.append(order_id)
        return PaymentResult(ok=True, ref=f"pay-{order_id}")


class TimeoutPayment:
    async def charge(self, order_id: str, amount_cents: int, sku: str, qty: int) -> PaymentResult:
        raise PaymentTimeout("timeout", order_id=order_id)


def build(payment=None, stock=None):
    store = FakeStore(stock)
    use_case = PlaceOrder(store, FakeGuard(), payment or OkPayment(), Settings())
    return store, use_case


@pytest.mark.asyncio
async def test_place_order_success():
    store, use_case = build()
    result = await use_case(PlaceOrderCommand(user_id="u1", sku="SKU-1", qty=2))

    assert result.order.status == "paid"
    assert result.remaining_stock == 3
    assert store.state["stock"]["SKU-1"] == 3
    assert {e["type"] for e in store.state["events"]} == {"order.created", "order.paid"}


@pytest.mark.asyncio
async def test_insufficient_stock_leaves_no_order():
    store, use_case = build(stock={"SKU-1": 1})
    with pytest.raises(InsufficientStock):
        await use_case(PlaceOrderCommand(user_id="u1", sku="SKU-1", qty=2))

    assert store.state["orders"] == {}
    assert store.state["stock"]["SKU-1"] == 1


@pytest.mark.asyncio
async def test_payment_timeout_compensates_stock():
    store, use_case = build(payment=TimeoutPayment(), stock={"SKU-1": 5})
    with pytest.raises(PaymentTimeout):
        await use_case(PlaceOrderCommand(user_id="u1", sku="SKU-1", qty=2))

    assert store.state["stock"]["SKU-1"] == 5
    order = next(iter(store.state["orders"].values()))
    assert order.status == "failed"
    assert order.fail_reason == "payment_timeout"
    assert "order.failed" in {e["type"] for e in store.state["events"]}


@pytest.mark.asyncio
async def test_idempotency_replay_returns_same_order():
    store, use_case = build()
    cmd = PlaceOrderCommand(user_id="u1", sku="SKU-1", qty=1, idempotency_key="k-1")

    first = await use_case(cmd)
    second = await use_case(cmd)

    assert second.duplicate is True
    assert second.order.order_id == first.order.order_id
    assert store.state["stock"]["SKU-1"] == 4


@pytest.mark.asyncio
async def test_invalid_qty_rejected():
    _, use_case = build()
    with pytest.raises(InvalidRequest):
        await use_case(PlaceOrderCommand(user_id="u1", sku="SKU-1", qty=0))
