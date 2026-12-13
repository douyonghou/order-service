"""集中配置：全部来自环境变量，便于 local / docker / k8s 三态复用同一份代码。

原则：代码里不写死任何环境相关的地址、端口、连接池参数。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict

BASE_DIR = Path(__file__).resolve().parents[1]


def _str(name: str, default: str) -> str:
    raw = os.getenv(name)
    return default if raw is None or raw.strip() == "" else raw.strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_str(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(_str(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = _str(name, "1" if default else "0").lower()
    return raw in ("1", "true", "yes", "on")


def _default_db_url() -> str:
    return f"sqlite+aiosqlite:///{BASE_DIR / 'data' / 'order.db'}"


@dataclass(frozen=True)
class Settings:
    # 服务标识（日志里出现，巡检按名字区分服务）
    service_name: str = "order-svc"

    # 存储
    db_url: str = ""
    db_echo: bool = False
    pool_size: int = 5
    max_overflow: int = 5
    pool_timeout: float = 3.0

    # 支付下游
    pay_url: str = "http://127.0.0.1:18081/pay"
    pay_timeout: float = 3.0
    pay_retries: int = 0

    # 下单
    lock_timeout: float = 3.0
    idempotency_ttl: int = 86400
    seed_stock: Dict[str, int] = field(default_factory=lambda: {"SKU-1": 100, "SKU-2": 50})

    # 观测
    log_level: str = "INFO"
    log_access: bool = True

    @property
    def backend(self) -> str:
        return "postgres" if self.db_url.startswith("postgresql") else "sqlite"

    @property
    def pool_mode(self) -> str:
        """sqlite 没有真正的连接池，池打满只能是应用层模拟。"""
        return "real" if self.backend == "postgres" else "simulated"


def load_settings() -> Settings:
    return Settings(
        service_name=_str("SERVICE_NAME", "order-svc"),
        db_url=_str("DB_URL", _default_db_url()),
        db_echo=_bool("DB_ECHO", False),
        pool_size=_int("DB_POOL_SIZE", 5),
        max_overflow=_int("DB_MAX_OVERFLOW", 5),
        pool_timeout=_float("DB_POOL_TIMEOUT", 3.0),
        pay_url=_str("PAY_URL", "http://127.0.0.1:18081/pay"),
        pay_timeout=_float("PAY_TIMEOUT", 3.0),
        pay_retries=_int("PAY_RETRIES", 0),
        lock_timeout=_float("LOCK_TIMEOUT", 3.0),
        idempotency_ttl=_int("IDEMPOTENCY_TTL", 86400),
        log_level=_str("LOG_LEVEL", "INFO"),
        log_access=_bool("LOG_ACCESS", True),
    )
