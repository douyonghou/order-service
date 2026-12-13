"""管理接口：故障注入与压测。仅用于演练，生产应关闭或加鉴权。"""
from __future__ import annotations

import asyncio
import time
from collections import Counter
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.domain.errors import DomainError
from app.domain.models import PlaceOrderCommand
from app.logging_setup import get_logger
from app.observability.metrics import labels

router = APIRouter(tags=["admin"], prefix="/admin")
logger = get_logger("order-svc.admin")


class FaultIn(BaseModel):
    db_slow_ms: Optional[int] = Field(default=None, ge=0, le=120_000)
    lock_hold_ms: Optional[int] = Field(default=None, ge=0, le=120_000)
    hold_conn_during_payment: Optional[bool] = None
    fail_fast: Optional[bool] = None
    reset: bool = False


class BurstIn(BaseModel):
    count: int = Field(default=20, ge=1, le=1000)
    concurrency: int = Field(default=10, ge=1, le=200)
    sku: str = "SKU-1"
    qty: int = Field(default=1, ge=1, le=100)
    amount_cents: int = Field(default=990, ge=0)


@router.get("/faults")
async def get_faults(request: Request) -> Dict[str, Any]:
    return request.app.state.context.faults.as_dict()


@router.post("/faults")
async def set_faults(payload: FaultIn, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.context
    # reset 先归零，其余字段再覆盖；两者可同时出现（reset 后立刻开某个故障）
    if payload.reset:
        ctx.faults.update(
            db_slow_ms=0, lock_hold_ms=0,
            hold_conn_during_payment=False, fail_fast=False,
        )
    ctx.faults.update(
        db_slow_ms=payload.db_slow_ms,
        lock_hold_ms=payload.lock_hold_ms,
        hold_conn_during_payment=payload.hold_conn_during_payment,
        fail_fast=payload.fail_fast,
    )
    state = ctx.faults.as_dict()
    logger.warning("event=faults_updated state=%s", state)
    return state


@router.post("/burst")
async def burst(payload: BurstIn, request: Request) -> Dict[str, Any]:
    """并发下单压测：真实走完下单链路，结果按结局分类统计。"""
    ctx = request.app.state.context
    sem = asyncio.Semaphore(payload.concurrency)
    error_samples: Dict[str, str] = {}

    async def one(index: int) -> str:
        async with sem:
            try:
                await ctx.place_order(PlaceOrderCommand(
                    user_id=f"burst-{index}",
                    sku=payload.sku,
                    qty=payload.qty,
                    amount_cents=payload.amount_cents,
                ))
                return "success"
            except DomainError as exc:
                return exc.code
            except Exception as exc:  # noqa: BLE001 - 统计需要真实分类
                key = f"error:{type(exc).__name__}"
                error_samples.setdefault(key, str(exc)[:200])
                return key

    started = time.perf_counter()
    logger.warning(
        "event=burst_started count=%s concurrency=%s sku=%s faults=%s",
        payload.count, payload.concurrency, payload.sku, ctx.faults.as_dict(),
    )
    outcomes = await asyncio.gather(*[one(i) for i in range(payload.count)])
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    summary = Counter(outcomes)
    ctx.metrics.inc("burst_total", labels(sku=payload.sku), payload.count)
    if error_samples:
        logger.error("event=burst_error_samples %s", error_samples)
    logger.warning(
        "event=burst_finished count=%s elapsed_ms=%s outcomes=%s",
        payload.count, elapsed_ms, dict(summary),
    )
    return {
        "count": payload.count,
        "concurrency": payload.concurrency,
        "elapsed_ms": elapsed_ms,
        "outcomes": dict(summary),
        "error_samples": error_samples,
        "faults": ctx.faults.as_dict(),
    }
