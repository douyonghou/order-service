"""领域模型：下单链路上的值对象与命令对象。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

ORDER_CREATED = "created"
ORDER_PAID = "paid"
ORDER_FAILED = "failed"


def new_order_id() -> str:
    return f"ord-{uuid.uuid4().hex[:12]}"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class Order:
    order_id: str
    user_id: str
    sku: str
    qty: int
    amount_cents: int
    status: str = ORDER_CREATED
    idempotency_key: str = ""
    payment_ref: str = ""
    fail_reason: str = ""
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "user_id": self.user_id,
            "sku": self.sku,
            "qty": self.qty,
            "amount_cents": self.amount_cents,
            "status": self.status,
            "payment_ref": self.payment_ref,
            "created_at": self.created_at,
        }


@dataclass
class PlaceOrderCommand:
    user_id: str
    sku: str
    qty: int
    amount_cents: int = 0
    idempotency_key: str = ""


@dataclass
class PaymentResult:
    ok: bool
    ref: str = ""
    provider_status: str = ""


@dataclass
class PlaceOrderResult:
    order: Order
    duplicate: bool = False
    remaining_stock: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order.to_dict(),
            "duplicate": self.duplicate,
            "remaining_stock": self.remaining_stock,
        }
