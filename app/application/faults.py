"""故障注入状态：运行时开关，不重启进程即可复现真实故障。

每个开关都对应一种真实机制的放大，不修改日志文本、不伪造返回值。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass
class Faults:
    # 事务内额外耗时（毫秒）：模拟慢查询，占住连接
    db_slow_ms: int = 0
    # 持锁额外耗时（毫秒）：扣完库存后继续持有行锁，制造锁争用
    lock_hold_ms: int = 0
    # 反模式开关：把支付网络调用放进事务里，连接被网络等待占死
    hold_conn_during_payment: bool = False
    # 下单强制失败（不调下游），用于验证失败路径与补偿
    fail_fast: bool = False

    def as_dict(self) -> dict:
        return asdict(self)

    def update(self, **kwargs) -> dict:
        for key, value in kwargs.items():
            if value is None:
                continue
            if not hasattr(self, key):
                raise ValueError(f"unknown fault: {key}")
            current = getattr(self, key)
            if isinstance(current, bool):
                setattr(self, key, bool(value))
            else:
                setattr(self, key, max(0, int(value)))
        return self.as_dict()

    @property
    def active(self) -> bool:
        return bool(
            self.db_slow_ms
            or self.lock_hold_ms
            or self.hold_conn_during_payment
            or self.fail_fast
        )
