"""健康与观测接口。

/healthz 只证明进程活着；/readyz 才查依赖（数据库），供 k8s 探针区分。
/metrics 输出 Prometheus 文本格式，只反映真实发生的事件。
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from app.infrastructure.db import health_check

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> Dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> Dict[str, Any]:
    ctx = request.app.state.context
    await health_check(ctx.engine)
    return {
        "status": "ready",
        "backend": ctx.settings.backend,
        "pool_mode": ctx.settings.pool_mode,
        "faults": ctx.faults.as_dict(),
    }


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(request: Request) -> str:
    return request.app.state.context.metrics.render()


@router.get("/api/inventory/{sku}")
async def inventory_of(sku: str, request: Request) -> Dict[str, Any]:
    ctx = request.app.state.context
    qty = await ctx.store.stock_of(sku)
    return {"sku": sku, "qty": qty}


@router.get("/api/outbox")
async def outbox_events(request: Request, limit: int = 20) -> Dict[str, Any]:
    events = await request.app.state.context.store.outbox_events(min(limit, 200))
    return {"events": events}
