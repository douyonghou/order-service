"""支付下游桩：可以真实地变慢 / 变错，用来制造上游超时与 5xx。

故意做成独立进程：只有真正的网络边界，才能压出真实的 httpx 超时。
"""
from __future__ import annotations

import asyncio
import os
import random
import uuid
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

SERVICE = "payment-stub"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


class FaultState:
    def __init__(self) -> None:
        self.delay_ms = _env_int("PAY_STUB_DELAY_MS", 0)
        self.error_rate = _env_float("PAY_STUB_ERROR_RATE", 0.0)
        self.error_status = _env_int("PAY_STUB_ERROR_STATUS", 502)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "delay_ms": self.delay_ms,
            "error_rate": self.error_rate,
            "error_status": self.error_status,
        }


faults = FaultState()
app = FastAPI(title=SERVICE, version="0.1.0")

# 幂等：同一个 order_id 重复扣款直接回原 ref
_charged: Dict[str, str] = {}


class PayIn(BaseModel):
    order_id: str = Field(min_length=1)
    amount_cents: int = 0
    sku: str = ""
    qty: int = 0


class FaultIn(BaseModel):
    delay_ms: int = Field(default=0, ge=0, le=120_000)
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    error_status: int = Field(default=502, ge=400, le=599)


@app.get("/healthz")
async def healthz() -> Dict[str, str]:
    return {"status": "ok", "service": SERVICE}


@app.get("/admin/faults")
async def get_faults() -> Dict[str, Any]:
    return faults.as_dict()


@app.post("/admin/faults")
async def set_faults(payload: FaultIn) -> Dict[str, Any]:
    faults.delay_ms = payload.delay_ms
    faults.error_rate = payload.error_rate
    faults.error_status = payload.error_status
    print(f"[{SERVICE}] faults updated: {faults.as_dict()}", flush=True)
    return faults.as_dict()


@app.post("/pay")
async def pay(payload: PayIn, request: Request) -> JSONResponse:
    if payload.order_id in _charged:
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok", "payment_ref": _charged[payload.order_id],
                "idempotent": True, "order_id": payload.order_id,
            },
        )

    if faults.delay_ms:
        await asyncio.sleep(faults.delay_ms / 1000)

    if faults.error_rate > 0 and random.random() < faults.error_rate:
        print(
            f"[{SERVICE}] injected error order_id={payload.order_id} "
            f"status={faults.error_status}",
            flush=True,
        )
        return JSONResponse(
            status_code=faults.error_status,
            content={"status": "error", "message": "injected failure"},
        )

    ref = f"pay-{uuid.uuid4().hex[:10]}"
    _charged[payload.order_id] = ref
    print(
        f"[{SERVICE}] charged order_id={payload.order_id} amount_cents={payload.amount_cents} ref={ref}",
        flush=True,
    )
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok", "payment_ref": ref, "idempotent": False,
            "order_id": payload.order_id,
        },
    )
