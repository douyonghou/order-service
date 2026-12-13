"""池闸门与故障开关的单测：验证"模拟"这一层本身是确定性的。"""
from __future__ import annotations

import pytest

from app.application.faults import Faults
from app.domain.errors import PoolTimeout
from app.infrastructure.db import _SemaphoreGuard
from app.observability.metrics import Metrics, labels


async def test_pool_guard_raises_pool_timeout_when_exhausted():
    metrics = Metrics()
    guard = _SemaphoreGuard(limit=1, timeout=0.1, metrics=metrics)

    async with guard.acquire():
        with pytest.raises(PoolTimeout):
            async with guard.acquire():
                pass  # pragma: no cover

    rendered = metrics.render()
    assert "db_pool_timeouts_total" in rendered
    assert 'mode="simulated"' in rendered


async def test_pool_guard_releases_after_use():
    guard = _SemaphoreGuard(limit=1, timeout=0.5, metrics=None)
    async with guard.acquire():
        pass
    async with guard.acquire():
        pass


def test_faults_update_and_reset_semantics():
    faults = Faults()
    assert faults.active is False

    state = faults.update(db_slow_ms=200, hold_conn_during_payment=True)
    assert state["db_slow_ms"] == 200
    assert state["hold_conn_during_payment"] is True
    assert faults.active is True

    # None 表示"本次不改"，负值被夹到 0
    faults.update(db_slow_ms=None, lock_hold_ms=-5)
    assert faults.db_slow_ms == 200
    assert faults.lock_hold_ms == 0

    with pytest.raises(ValueError):
        faults.update(unknown_fault=1)


def test_metrics_render_is_prometheus_like():
    metrics = Metrics()
    metrics.inc("orders_total", labels(outcome="success"))
    metrics.observe_ms("order_place", 12.5, labels(outcome="success"))

    rendered = metrics.render()
    assert 'orders_total{outcome="success"} 1' in rendered
    assert 'order_place_ms_sum{outcome="success"} 12.500' in rendered
    assert 'order_place_ms_count{outcome="success"} 1' in rendered
