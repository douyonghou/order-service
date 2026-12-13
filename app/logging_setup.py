"""结构化日志：单行 key=value，便于 grep 与后续日志采集。

格式刻意保持 `LEVEL` 大写英文，命中事故巡检的 ERROR_PATTERNS
（ERROR / FATAL / panic / OOMKilled / Exception）。
"""
from __future__ import annotations

import logging
import sys
from contextvars import ContextVar
from typing import Optional

request_id_var: ContextVar[str] = ContextVar("request_id", default="")

_FORMAT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        rid = request_id_var.get()
        if rid and "request_id=" not in record.getMessage():
            record.msg = f"request_id={rid} " + str(record.msg)
            record.args = record.args or ()
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))
    handler.addFilter(RequestIdFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # uvicorn 的访问日志与我们的访问日志重复，关掉
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("sqlalchemy.engine").propagate = False
    # httpx 每个请求都打一条 INFO，会淹没业务日志
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def set_request_id(rid: str) -> None:
    request_id_var.set(rid)


def current_request_id() -> Optional[str]:
    return request_id_var.get() or None
