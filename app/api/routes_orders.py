"""下单相关 HTTP 接口：只做参数校验与状态码映射，业务全在下单用例里。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.application.place_order import PlaceOrder
from app.domain.errors import OrderNotFound
from app.domain.models import PlaceOrderCommand

router = APIRouter(tags=["orders"])


class PlaceOrderIn(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    sku: str = Field(min_length=1, max_length=32)
    qty: int = Field(gt=0, le=1000)
    amount_cents: int = Field(default=0, ge=0)
    idempotency_key: str = Field(default="", max_length=64)


def _ctx(request: Request):
    return request.app.state.context


@router.post("/api/orders")
async def place_order(payload: PlaceOrderIn, request: Request) -> JSONResponse:
    ctx = _ctx(request)
    use_case: PlaceOrder = ctx.place_order
    result = await use_case(
        PlaceOrderCommand(
            user_id=payload.user_id,
            sku=payload.sku,
            qty=payload.qty,
            amount_cents=payload.amount_cents,
            idempotency_key=payload.idempotency_key,
        )
    )
    # 幂等重放返回 200，首次创建返回 201
    status_code = 200 if result.duplicate else 201
    return JSONResponse(status_code=status_code, content=result.to_dict())


@router.get("/api/orders/{order_id}")
async def get_order(order_id: str, request: Request) -> Dict[str, Any]:
    order = await _ctx(request).store.get_order(order_id)
    if order is None:
        raise OrderNotFound(f"order not found: {order_id}", order_id=order_id)
    return {"order": order.to_dict()}
