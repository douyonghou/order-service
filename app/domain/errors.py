"""领域异常：每个异常自带 HTTP 语义，路由层只做映射不做判断。"""
from __future__ import annotations

from typing import Any, Dict


class DomainError(Exception):
    code = "domain_error"
    http_status = 400

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details: Dict[str, Any] = {k: v for k, v in details.items() if v is not None}

    def to_dict(self) -> Dict[str, Any]:
        return {"error": self.code, "message": self.message, "detail": self.details}


class InvalidRequest(DomainError):
    code = "invalid_request"
    http_status = 422


class InventoryNotFound(DomainError):
    code = "inventory_not_found"
    http_status = 404


class InsufficientStock(DomainError):
    code = "insufficient_stock"
    http_status = 409


class OrderNotFound(DomainError):
    code = "order_not_found"
    http_status = 404


class PoolTimeout(DomainError):
    """等待数据库连接超时——真实服务里最常见的雪崩起点。"""

    code = "db_pool_timeout"
    http_status = 429


class PaymentTimeout(DomainError):
    code = "payment_timeout"
    http_status = 504


class PaymentUnavailable(DomainError):
    code = "payment_unavailable"
    http_status = 503


class PaymentFailed(DomainError):
    code = "payment_failed"
    http_status = 502
