"""活动日历（促销 / Deal / 秒杀窗口）数据源：FR-019 / §9.2.1「自然销售窗口（剔除取消与活动峰值）」。

数据源定义（唯一权威来源；禁止从销量序列反推活动窗口，避免循环论证）：
- 本地 JSON 文件：默认 `data/activities/promotions.json`，可用环境变量 `APP_ACTIVITIES_FILE` 覆盖；
- 结构：`{"items": [{"sku": "DRS-RD-S", "start_date": "2026-12-10", "end_date": "2026-12-12",
  "label": "圣诞秒杀", "source": "运营活动日历"}]}`；
- 窗口为闭区间 [start_date, end_date]，按 SKU 精确匹配；
- 文件不存在 → status="missing"；存在但无可用窗口 → "empty"；JSON 损坏 → "error"；
  后三种情况都返回空窗口，不臆造活动窗口，并在补货证据里显式标注「未剔除」。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.config import ACTIVITIES_FILE


def _coerce_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class ActivityWindow:
    """一个已登记的活动窗口（闭区间）。"""

    sku: str
    start_date: date
    end_date: date
    label: str = ""
    source: str = ""

    def covers(self, day: date, sku: str | None = None) -> bool:
        if sku is not None and self.sku != sku:
            return False
        return self.start_date <= day <= self.end_date

    @property
    def text(self) -> str:
        name = self.label or "活动"
        return f"{name} {self.start_date.isoformat()}~{self.end_date.isoformat()}（{self.source or '活动日历'}）"


@dataclass(frozen=True)
class ActivityCalendar:
    path: str
    status: str  # ok | empty | missing | error
    windows: tuple[ActivityWindow, ...]
    note: str
    skipped_invalid: int = 0


def load_activity_calendar(
    path: Path | str | None = None,
    *,
    sku: str | None = None,
) -> ActivityCalendar:
    """读取活动日历；任何异常都降级为空窗口 + 明确状态，不编造活动窗口。"""
    resolved = Path(path) if path is not None else ACTIVITIES_FILE
    if not resolved.exists():
        return ActivityCalendar(
            path=str(resolved), status="missing", windows=(),
            note="活动日历文件不存在：未剔除活动峰值（按自然销售窗口原样统计）",
        )
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return ActivityCalendar(
            path=str(resolved), status="error", windows=(),
            note=f"活动日历读取失败（{type(exc).__name__}）：未剔除活动峰值",
        )
    items: Any = raw.get("items") if isinstance(raw, Mapping) else raw
    if not isinstance(items, list):
        return ActivityCalendar(
            path=str(resolved), status="error", windows=(),
            note="活动日历结构非法（缺少 items 列表）：未剔除活动峰值",
        )
    windows: list[ActivityWindow] = []
    skipped = 0
    for item in items:
        if not isinstance(item, Mapping):
            skipped += 1
            continue
        start = _coerce_date(item.get("start_date"))
        end = _coerce_date(item.get("end_date"))
        item_sku = str(item.get("sku") or "").strip()
        if not item_sku or start is None or end is None or end < start:
            skipped += 1
            continue
        if sku is not None and item_sku != sku:
            continue
        windows.append(
            ActivityWindow(
                sku=item_sku,
                start_date=start,
                end_date=end,
                label=str(item.get("label") or ""),
                source=str(item.get("source") or ""),
            )
        )
    windows.sort(key=lambda w: (w.start_date, w.end_date, w.sku))
    if not windows:
        note = (
            f"活动日历已加载但无匹配窗口（{sku or '全部 SKU'}）：未剔除活动峰值"
            if sku is not None
            else "活动日历已加载但无活动窗口：未剔除活动峰值"
        )
        return ActivityCalendar(path=str(resolved), status="empty", windows=(), note=note, skipped_invalid=skipped)
    return ActivityCalendar(
        path=str(resolved), status="ok", windows=tuple(windows),
        note=f"已加载 {len(windows)} 个活动窗口（{resolved.name}）", skipped_invalid=skipped,
    )


def window_for(day: date, sku: str, windows: Sequence[ActivityWindow]) -> ActivityWindow | None:
    for window in windows:
        if window.covers(day, sku):
            return window
    return None


def _anomaly_range(start: Any, end: Any) -> tuple[date, date] | None:
    first = _coerce_date(start)
    last = _coerce_date(end) or first
    return (first, last) if first is not None and last is not None else None


def uncovered_promo_spikes(
    anomalies: Sequence[Any], sku: str, windows: Sequence[ActivityWindow]
) -> tuple[Any, ...]:
    """疑似促销峰值中未被活动日历覆盖的条目（仅提示，不自动剔除）。"""
    uncovered: list[Any] = []
    for anomaly in anomalies:
        if getattr(anomaly, "kind", "") != "suspected_promo_spike":
            continue
        span = _anomaly_range(getattr(anomaly, "start", None), getattr(anomaly, "end", None))
        if span is None:
            uncovered.append(anomaly)
            continue
        first, last = span
        covered = False
        cursor = first
        while cursor <= last:
            if window_for(cursor, sku, windows) is not None:
                covered = True
                break
            cursor += timedelta(days=1)
        if not covered:
            uncovered.append(anomaly)
    return tuple(uncovered)


__all__ = [
    "ActivityCalendar",
    "ActivityWindow",
    "load_activity_calendar",
    "uncovered_promo_spikes",
    "window_for",
]
