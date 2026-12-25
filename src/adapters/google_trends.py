"""Google Trends 趋势适配器（从 docs/爬虫/google_trends_demo.py 拆出，去除 Streamlit 耦合）。

保留原算法：月度序列 → 前后半段均值 ±10% 判 up/down/stable，变化率与峰值月份。
429 限流 / 未装 pytrends / 网络异常时不自动高频重试，返回 None 并保留 last_error，
由上层选品 Agent 按「显式降级」处理。原 docs/爬虫/google_trends_demo.py 保留不动。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

MARKETPLACES = {
    "US": {"label": "美国 (US)", "hl": "en-US", "geo": ""},
    "UK": {"label": "英国 (UK)", "hl": "uk-UK", "geo": "GB"},
    "DE": {"label": "德国 (DE)", "hl": "de-DE", "geo": "DE"},
    "JP": {"label": "日本 (JP)", "hl": "jp-JP", "geo": "JP"},
    "CA": {"label": "加拿大 (CA)", "hl": "ca-CA", "geo": "CA"},
}
_GEO_MAP = {"US": "", "UK": "GB", "DE": "DE", "JP": "JP", "CA": "CA"}
_TIMEFRAMES = {"3m": "today 3-m", "6m": "today 6-m", "12m": "today 12-m", "5y": "today 5-y"}


def timeframe_to_pytrends(timeframe: str) -> str:
    return _TIMEFRAMES.get(timeframe, "today 12-m")


class GoogleTrendsProvider:
    DATA_SOURCE_LABEL = {
        "US": "Google Trends（美国）", "UK": "Google Trends（英国）",
        "DE": "Google Trends（德国）", "JP": "Google Trends（日本）",
        "CA": "Google Trends（加拿大）",
    }

    def __init__(self) -> None:
        self.last_error: Exception | None = None

    def fetch(
        self, keyword: str, marketplace: str = "US", timeframe: str = "12m"
    ) -> dict[str, Any] | None:
        try:
            from pytrends.request import TrendReq

            self.last_error = None
            proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None
            pytrends = TrendReq(
                hl=("en-US" if marketplace == "US" else f"{marketplace.lower()}-{marketplace}"),
                timeout=15,
                requests_args=({"proxies": {"https": proxy, "http": proxy}} if proxy else {}),
            )
            kw = [keyword] if isinstance(keyword, str) else keyword
            tf = timeframe_to_pytrends(timeframe)
            pytrends.build_payload(kw, cat=0, timeframe=tf, geo=_GEO_MAP.get(marketplace, ""), gprop="")
            df = pytrends.interest_over_time()
            if df is None or df.empty:
                return None
            if "isPartial" in df.columns:
                df = df.drop(columns=["isPartial"])
            values = df[kw[0]].tolist() if kw[0] in df.columns else []
            if not values:
                return None
            return self.compute_from_series(df[kw[0]], keyword, marketplace, timeframe)
        except Exception as exc:  # noqa: BLE001 - 限流/无依赖/网络异常均交由上层显式降级
            self.last_error = exc
            return None

    def compute_from_series(
        self, series: Any, keyword: str, marketplace: str = "US", timeframe: str = "12m"
    ) -> dict[str, Any] | None:
        monthly = self._to_monthly(series)
        if not monthly:
            return None
        direction = self._compute_direction(monthly)
        growth, evidence, formula = self._compute_growth(monthly)
        peak_months = self._compute_peak_months(monthly)
        return {
            "direction": direction,
            "growth": growth,
            "yoy_growth": growth,  # 原实现：前后半段均值变化率，非严格同比
            "evidence": evidence,
            "formula": formula,
            "peak_months": peak_months,
            "data": [{"date": str(d), "value": round(float(v), 1)} for d, v in monthly.items()],
            "source": self.DATA_SOURCE_LABEL.get(marketplace, "Google Trends"),
            "confidence": "Medium",
            "data_timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "keyword": keyword,
            "marketplace": marketplace,
            "timeframe": timeframe,
        }

    def _to_monthly(self, series: Any) -> dict:
        try:
            import numpy as np

            if hasattr(series.index, "to_period"):
                monthly = series.groupby(series.index.to_period("M")).mean()
            else:
                monthly = series.resample("ME").mean()
            monthly = monthly.replace(0, np.nan).interpolate().fillna(0)
            return monthly.to_dict()
        except Exception:
            return {}

    def _compute_direction(self, monthly: dict) -> str:
        if len(monthly) < 4:
            return "stable"
        values = list(monthly.values())
        half = len(values) // 2
        recent = sum(values[half:]) / len(values[half:]) if values[half:] else 0
        earlier = sum(values[:half]) / len(values[:half]) if values[:half] else 0
        if earlier > 0 and recent > earlier * 1.1:
            return "up"
        if earlier > 0 and recent < earlier * 0.9:
            return "down"
        return "stable"

    def _compute_growth(self, monthly: dict) -> tuple[float, dict[str, Any], str]:
        items = list(monthly.items())
        half = len(items) // 2
        earlier_items, recent_items = dict(items[:half]), dict(items[half:])
        earlier_vals, recent_vals = list(earlier_items.values()), list(recent_items.values())
        avg_earlier = sum(earlier_vals) / len(earlier_vals) if earlier_vals else 0
        avg_recent = sum(recent_vals) / len(recent_vals) if recent_vals else 0
        evidence = {
            "earlier_period": {str(d): round(float(v), 1) for d, v in earlier_items.items()},
            "recent_period": {str(d): round(float(v), 1) for d, v in recent_items.items()},
            "earlier_avg": round(avg_earlier, 2),
            "recent_avg": round(avg_recent, 2),
        }
        if avg_earlier == 0:
            return 0.0, evidence, "N/A (earlier average is 0)"
        growth = round((avg_recent - avg_earlier) / avg_earlier * 100, 1)
        formula = f"({avg_recent:.1f} - {avg_earlier:.1f}) / {avg_earlier:.1f} × 100 = {growth}%"
        return growth, evidence, formula

    def _compute_peak_months(self, monthly: dict) -> list[dict[str, Any]]:
        if len(monthly) < 3:
            return []
        peaks: list[dict[str, Any]] = []
        for dt, val in sorted(monthly.items(), key=lambda x: x[1], reverse=True)[:3]:
            try:
                label = str(dt)
                month = int(dt.month) if hasattr(dt, "month") else int(label.split("-")[1])
                year = int(dt.year) if hasattr(dt, "year") else int(label.split("-")[0])
                peaks.append(
                    {"rank": len(peaks) + 1, "month": month, "year": year,
                     "label": label, "value": round(float(val), 1)}
                )
            except (ValueError, IndexError):
                pass
        return peaks
