"""组合根：唯一把具体适配器绑定到端口的地方。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from app.application.faults import Faults
from app.application.place_order import PlaceOrder
from app.config import Settings
from app.infrastructure.db import make_guard
from app.infrastructure.payment import HttpPaymentGateway
from app.infrastructure.store import SqlStore
from app.observability.metrics import Metrics


@dataclass
class AppContext:
    settings: Settings
    engine: AsyncEngine
    store: SqlStore
    guard: Any
    faults: Faults
    metrics: Metrics
    place_order: PlaceOrder


def build_context(engine: AsyncEngine, settings: Settings) -> AppContext:
    store = SqlStore(engine)
    metrics = Metrics()
    faults = Faults()
    guard = make_guard(settings, metrics)
    payment = HttpPaymentGateway(settings)
    return AppContext(
        settings=settings,
        engine=engine,
        store=store,
        guard=guard,
        faults=faults,
        metrics=metrics,
        place_order=PlaceOrder(
            store, guard, payment, settings, faults=faults, metrics=metrics,
        ),
    )
