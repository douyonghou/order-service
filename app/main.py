"""FastAPI 装配层：中间件、异常映射、启动时建表与组合根。"""
from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import routes_admin, routes_health, routes_orders
from app.composition import build_context
from app.config import load_settings
from app.domain.errors import DomainError
from app.infrastructure.db import create_engine, init_schema
from app.logging_setup import (
    current_request_id, get_logger, set_request_id, setup_logging,
)
from app.observability.metrics import labels

settings = load_settings()
setup_logging(settings.log_level)
logger = get_logger("order-svc.api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine = create_engine(settings)
    await init_schema(engine, settings)
    app.state.context = build_context(engine, settings)
    logger.info(
        "event=service_started service=%s backend=%s pay_url=%s pay_timeout=%ss",
        settings.service_name, settings.backend, settings.pay_url, settings.pay_timeout,
    )
    try:
        yield
    finally:
        await engine.dispose()
        logger.info("event=service_stopped service=%s", settings.service_name)


app = FastAPI(title="order-service", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def request_context(request: Request, call_next):
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    set_request_id(rid)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "request_id=%s method=%s path=%s failed", rid, request.method, request.url.path
        )
        set_request_id("")
        raise
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    response.headers["x-request-id"] = rid
    context = getattr(request.app.state, "context", None)
    if context is not None:
        context.metrics.inc(
            "http_requests_total",
            labels(method=request.method, path=request.url.path, status=response.status_code),
        )
    if settings.log_access:
        logger.info(
            "request_id=%s method=%s path=%s status=%s dur_ms=%s",
            rid, request.method, request.url.path, response.status_code, elapsed_ms,
        )
    if response.status_code >= 500:
        logger.error(
            "request_id=%s method=%s path=%s status=%s dur_ms=%s upstream_failure",
            rid, request.method, request.url.path, response.status_code, elapsed_ms,
        )
    set_request_id("")
    return response


@app.exception_handler(DomainError)
async def _domain_error(_: Request, exc: DomainError) -> JSONResponse:
    payload = exc.to_dict()
    payload["request_id"] = current_request_id() or ""
    return JSONResponse(status_code=exc.http_status, content=payload)


@app.exception_handler(Exception)
async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("event=unhandled_exception type=%s", type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "message": str(exc)[:200]},
    )


app.include_router(routes_orders.router)
app.include_router(routes_health.router)
app.include_router(routes_admin.router)
