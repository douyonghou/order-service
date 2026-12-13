"""极简 Prometheus 指标：不引第三方库，直接输出文本格式。

只统计真实发生的事件（真实的下单、真实的池超时），不做推算。
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional, Tuple

Labels = Optional[Tuple[Tuple[str, str], ...]]


def _fmt_labels(labels: Labels) -> str:
    if not labels:
        return ""
    body = ",".join(f'{k}="{v}"' for k, v in labels)
    return "{" + body + "}"


class Metrics:
    def __init__(self) -> None:
        self._counters: Dict[Tuple[str, Labels], float] = {}
        self._gauges: Dict[Tuple[str, Labels], float] = {}

    def inc(self, name: str, labels: Labels = None, value: float = 1.0) -> None:
        key = (name, labels)
        self._counters[key] = self._counters.get(key, 0.0) + value

    def gauge_inc(self, name: str, labels: Labels = None, value: float = 1.0) -> None:
        key = (name, labels)
        self._gauges[key] = self._gauges.get(key, 0.0) + value

    def gauge_set(self, name: str, value: float, labels: Labels = None) -> None:
        self._gauges[(name, labels)] = value

    def observe_ms(self, name: str, ms: float, labels: Labels = None) -> None:
        self.inc(f"{name}_ms_sum", labels, ms)
        self.inc(f"{name}_ms_count", labels, 1.0)

    def render(self) -> str:
        lines = []
        for (name, labels), value in sorted(self._counters.items()):
            lines.append(f"{name}{_fmt_labels(labels)} {_fmt_number(value)}")
        for (name, labels), value in sorted(self._gauges.items()):
            lines.append(f"{name}{_fmt_labels(labels)} {_fmt_number(value)}")
        return "\n".join(lines) + "\n"

    def snapshot(self) -> Dict[str, float]:
        out = {}
        for (name, labels), value in {**self._counters, **self._gauges}.items():
            key = name + _fmt_labels(labels)
            out[key] = value
        return out


def _fmt_number(value: float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return f"{value:.3f}"


def labels(**kwargs: Iterable[str]) -> Labels:
    return tuple(sorted((k, str(v)) for k, v in kwargs.items()))
