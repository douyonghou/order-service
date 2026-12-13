"""PaymentGateway 实现：真实 HTTP 调用下游支付桩，失败如实上抛并落 ERROR 日志。"""
from __future__ import annotations

import httpx

from app.config import Settings
from app.domain.errors import PaymentFailed, PaymentTimeout, PaymentUnavailable
from app.domain.models import PaymentResult
from app.logging_setup import get_logger

logger = get_logger("order-svc.payment")


class HttpPaymentGateway:
    def __init__(self, settings: Settings) -> None:
        self._url = settings.pay_url
        self._timeout = settings.pay_timeout
        self._service = settings.service_name

    async def charge(
        self, order_id: str, amount_cents: int, sku: str, qty: int
    ) -> PaymentResult:
        payload = {
            "order_id": order_id, "amount_cents": amount_cents,
            "sku": sku, "qty": qty,
        }
        timeout = httpx.Timeout(self._timeout)
        # trust_env=False：容器/WSL 里常配了 http_proxy，探测与调用都不该走代理
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(self._url, json=payload)
        except httpx.TimeoutException as exc:
            logger.error(
                "event=payment_timeout order_id=%s sku=%s timeout=%ss err=%s",
                order_id, sku, self._timeout, type(exc).__name__,
            )
            raise PaymentTimeout(
                f"payment timeout after {self._timeout}s",
                order_id=order_id, timeout=self._timeout,
            ) from exc
        except httpx.HTTPError as exc:
            logger.error(
                "event=payment_unavailable order_id=%s sku=%s url=%s err=%s: %s",
                order_id, sku, self._url, type(exc).__name__, str(exc)[:160],
            )
            raise PaymentUnavailable(
                "payment provider unreachable", order_id=order_id, url=self._url,
            ) from exc

        if response.status_code >= 500:
            logger.error(
                "event=payment_upstream_5xx order_id=%s status=%s body=%s",
                order_id, response.status_code, response.text[:160],
            )
            raise PaymentFailed(
                "payment provider returned 5xx",
                order_id=order_id, upstream_status=response.status_code,
            )
        if response.status_code >= 400:
            logger.error(
                "event=payment_rejected order_id=%s status=%s body=%s",
                order_id, response.status_code, response.text[:160],
            )
            raise PaymentFailed(
                "payment rejected", order_id=order_id,
                upstream_status=response.status_code,
            )

        try:
            body = response.json()
        except ValueError:
            body = {}
        return PaymentResult(
            ok=True,
            ref=str(body.get("payment_ref") or body.get("id") or ""),
            provider_status=str(body.get("status", "ok")),
        )
