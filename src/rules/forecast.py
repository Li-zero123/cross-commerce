"""销量预测（确定性基线；不训练机器学习模型）。

口径（冻结决策：7d/30d 移动平均 + 区间假设）：
- 基线日销 = 7d 与 30d 日均销量的等权平均；仅一个窗口可用时用该窗口日均；
- 趋势：7d 日均相对 30d 日均偏离 > +10% 为 up、< -10% 为 down，否则 stable；
- 区间：半宽 = max(10%, |7d−30d|÷30d)，上限 50%；仅长窗口时按 ±25% 假设；
- 置信度（启发式分档，非统计保证）：双窗口且 30d 净销量 ≥ 100 且偏离 ≤ 20% → high；
  双窗口且 30d 净销量 ≥ 30 → medium；其余（样本不足/单窗口）→ low；
- 无窗口或最长窗口销量缺失 → status="unknown"、baseline=None，不臆造数值；
- 逐日序列可选：仅标注「疑似断货（连续 ≥3 天 0 销量）」与「疑似促销峰值（单日 > 3×中位数 且 ≥5 件）」，
  只做提示，需人工核实，不把未核实原因当事实；
- 预测结果可作为补货目标库存输入与库存优化可售天数输入，不直接触发下单。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from typing import Any, Mapping, Sequence

from src.domain.money import to_decimal
from src.rules.replenishment import SalesWindow

TREND_THRESHOLD_PCT = Decimal("10")
DEFAULT_HALF_WIDTH_PCT = Decimal("25")
MIN_HALF_WIDTH_PCT = Decimal("10")
MAX_HALF_WIDTH_PCT = Decimal("50")
STOCKOUT_MIN_CONSECUTIVE_ZERO_DAYS = 3
PROMO_SPIKE_MULTIPLIER = Decimal("3")
PROMO_SPIKE_MIN_UNITS = 5

_FOUR = Decimal("0.0001")


def _q(value: Decimal) -> Decimal:
    return value.quantize(_FOUR, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ForecastAnomaly:
    kind: str  # suspected_stockout | suspected_promo_spike
    start: str | None
    end: str | None
    value: str
    note: str


@dataclass(frozen=True)
class SalesForecast:
    status: str  # "ok" | "unknown"
    reason: str | None
    baseline_daily: Decimal | None
    low_daily: Decimal | None
    high_daily: Decimal | None
    half_width_pct: Decimal | None
    trend: str  # "up" | "down" | "stable" | "unknown"
    trend_pct: Decimal | None
    confidence: str  # "high" | "medium" | "low"
    short_window_days: int | None
    short_units: Decimal | None
    rate_short: Decimal | None
    long_window_days: int | None
    long_units: Decimal | None
    rate_long: Decimal | None
    anomalies: tuple[ForecastAnomaly, ...]
    anomalies_status: str  # "ok" | "no_series"
    assumptions: tuple[str, ...]
    limitations: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.baseline_daily is not None

    def as_metrics(self) -> dict[str, Any]:
        def s(value: Any) -> str | None:
            return str(value) if value is not None else None

        return {
            "status": self.status,
            "reason": self.reason,
            "baseline_daily": s(self.baseline_daily),
            "low_daily": s(self.low_daily),
            "high_daily": s(self.high_daily),
            "half_width_pct": s(self.half_width_pct),
            "trend": self.trend,
            "trend_pct": s(self.trend_pct),
            "confidence": self.confidence,
            "rate_7d_like": s(self.rate_short),
            "rate_long": s(self.rate_long),
        }


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_day(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        return None


def _detect_anomalies(daily_units: Sequence[tuple[str, Any]]) -> tuple[ForecastAnomaly, ...]:
    points: list[tuple[date, int]] = []
    for day_raw, units_raw in daily_units:
        day = _coerce_day(day_raw)
        units = _as_int(units_raw)
        if day is None or units is None or units < 0:
            continue
        points.append((day, units))
    if not points:
        return ()
    points.sort(key=lambda p: p[0])

    anomalies: list[ForecastAnomaly] = []
    zero_start: date | None = None
    zero_end: date | None = None
    zero_count = 0
    for day, units in points:
        is_next = zero_end is not None and day == zero_end + timedelta(days=1)
        if units == 0:
            if zero_start is None:
                zero_start = day
                zero_count = 1
            elif is_next:
                zero_count += 1
            else:
                if zero_count >= STOCKOUT_MIN_CONSECUTIVE_ZERO_DAYS and zero_start and zero_end:
                    anomalies.append(_zero_anomaly(zero_start, zero_end, zero_count))
                zero_start, zero_count = day, 1
            zero_end = day
        else:
            if zero_count >= STOCKOUT_MIN_CONSECUTIVE_ZERO_DAYS and zero_start and zero_end:
                anomalies.append(_zero_anomaly(zero_start, zero_end, zero_count))
            zero_start = zero_end = None
            zero_count = 0
    if zero_count >= STOCKOUT_MIN_CONSECUTIVE_ZERO_DAYS and zero_start and zero_end:
        anomalies.append(_zero_anomaly(zero_start, zero_end, zero_count))

    all_units = [u for _, u in points]
    med = Decimal(str(median(all_units)))
    threshold = max(Decimal(PROMO_SPIKE_MIN_UNITS), med * PROMO_SPIKE_MULTIPLIER)
    for day, units in points:
        if Decimal(units) > threshold:
            anomalies.append(
                ForecastAnomaly(
                    kind="suspected_promo_spike",
                    start=day.isoformat(),
                    end=day.isoformat(),
                    value=f"{units} 件",
                    note=f"单日销量 {units} 件超过中位数 {med} 的 3 倍且 ≥5 件，疑似促销/活动峰值，需人工核实",
                )
            )
    anomalies.sort(key=lambda a: (a.start or "", a.kind))
    return tuple(anomalies)


def _zero_anomaly(start: date, end: date, count: int) -> ForecastAnomaly:
    return ForecastAnomaly(
        kind="suspected_stockout",
        start=start.isoformat(),
        end=end.isoformat(),
        value=f"连续 {count} 天 0 销量",
        note="连续 ≥3 天销量为 0，疑似断货/未上架/未投广告，需人工核实",
    )


def _base_assumptions() -> tuple[str, ...]:
    return (
        "基线日销 = 7d 与 30d 日均销量的等权平均（两窗口齐全时）；仅一个窗口可用时用该窗口日均",
        "趋势按 7d 日均相对 30d 日均偏离 ±10% 判定 up / down / stable",
        "区间半宽 = max(10%, |7d−30d| ÷ 30d)，上限 50%；仅长窗口时按 ±25% 假设",
        "置信度按长窗口净销量与窗口偏离度做启发式分档（high/medium/low），不是统计置信区间",
    )


def _unknown(reason: str, *, windows: Sequence[SalesWindow], extra_limitation: str | None = None) -> SalesForecast:
    limitations = [
        "预测是确定性基线，不是 ML 需求预测，也不代表促销/季节性因果增量",
        "缺销量窗口时返回「未知」与低置信，不编造数值",
    ]
    if extra_limitation:
        limitations.append(extra_limitation)
    short = min((w for w in windows if 0 < int(w.days) <= 7), key=lambda w: int(w.days), default=None)
    long = max(windows, key=lambda w: int(w.days), default=None)
    return SalesForecast(
        status="unknown",
        reason=reason,
        baseline_daily=None,
        low_daily=None,
        high_daily=None,
        half_width_pct=None,
        trend="unknown",
        trend_pct=None,
        confidence="low",
        short_window_days=int(short.days) if short else None,
        short_units=to_decimal(short.net_units) if short and short.net_units is not None else None,
        rate_short=None,
        long_window_days=int(long.days) if long else None,
        long_units=to_decimal(long.net_units) if long and long.net_units is not None else None,
        rate_long=None,
        anomalies=(),
        anomalies_status="no_series",
        assumptions=_base_assumptions(),
        limitations=tuple(limitations),
    )


def forecast_sales(
    windows: Sequence[SalesWindow] | None,
    *,
    daily_units: Sequence[tuple[str, Any]] | None = None,
) -> SalesForecast:
    """确定性销量基线预测；返回值只依赖输入，不调用模型、不访问网络。"""
    wins = tuple(windows or ())
    for window in wins:
        if int(window.days) <= 0:
            raise ValueError(f"销售窗口天数必须为正: {window.days!r}")
    if not wins:
        return _unknown("无销量窗口数据，无法预测", windows=wins)

    long = max(wins, key=lambda w: int(w.days))
    short_candidates = [w for w in wins if 0 < int(w.days) < int(long.days) and int(w.days) <= 7]
    short = max(short_candidates, key=lambda w: int(w.days)) if short_candidates else None

    if long.net_units is None:
        return _unknown(f"最长销售窗口（{int(long.days)}d）销量缺失，无法预测", windows=wins)

    long_days = int(long.days)
    long_units = to_decimal(long.net_units)
    rate_long = _q(long_units / Decimal(long_days))

    limitations: list[str] = [
        "预测是确定性基线，不是 ML 需求预测，也不代表促销/季节性因果增量",
        "窗口聚合无法区分促销与断货；逐日序列仅标注疑似异常，需人工核实，不作事实结论",
    ]
    anomalies: tuple[ForecastAnomaly, ...] = ()
    anomalies_status = "no_series"
    if daily_units:
        anomalies = _detect_anomalies(daily_units)
        anomalies_status = "ok"

    if short is None or short.net_units is None:
        half_pct = DEFAULT_HALF_WIDTH_PCT
        if short is None:
            limitations.append("缺少 ≤7d 的短窗口，仅用最长窗口日均作基线，置信度 low")
        else:
            limitations.append(f"短窗口（{int(short.days)}d）销量缺失，仅用最长窗口日均作基线，置信度 low")
        baseline = rate_long
        low = _q(baseline * (Decimal(1) - half_pct / Decimal(100)))
        high = _q(baseline * (Decimal(1) + half_pct / Decimal(100)))
        if baseline == 0:
            limitations.append("最长窗口销量为 0，预测基线为 0（可能缺货/未起量），需人工核实")
        return SalesForecast(
            status="ok",
            reason=None,
            baseline_daily=baseline,
            low_daily=max(Decimal("0"), low),
            high_daily=high,
            half_width_pct=half_pct,
            trend="unknown",
            trend_pct=None,
            confidence="low",
            short_window_days=int(short.days) if short else None,
            short_units=to_decimal(short.net_units) if short and short.net_units is not None else None,
            rate_short=None,
            long_window_days=long_days,
            long_units=long_units,
            rate_long=rate_long,
            anomalies=anomalies,
            anomalies_status=anomalies_status,
            assumptions=_base_assumptions(),
            limitations=tuple(limitations),
        )

    short_days = int(short.days)
    short_units = to_decimal(short.net_units)
    rate_short = _q(short_units / Decimal(short_days))
    baseline = _q((rate_short + rate_long) / Decimal(2))

    if rate_long > 0:
        trend_pct = _q((rate_short - rate_long) / rate_long * Decimal(100))
        if trend_pct > TREND_THRESHOLD_PCT:
            trend = "up"
        elif trend_pct < -TREND_THRESHOLD_PCT:
            trend = "down"
        else:
            trend = "stable"
        spread_pct = abs(trend_pct)
    elif rate_short > 0:
        trend_pct = None
        trend = "up"
        spread_pct = Decimal(100)
    else:
        trend_pct = Decimal("0")
        trend = "stable"
        spread_pct = Decimal("0")

    half_pct = min(MAX_HALF_WIDTH_PCT, max(MIN_HALF_WIDTH_PCT, spread_pct))
    low = max(Decimal("0"), _q(baseline * (Decimal(1) - half_pct / Decimal(100))))
    high = _q(baseline * (Decimal(1) + half_pct / Decimal(100)))

    if long_units >= Decimal(100) and spread_pct <= Decimal(20):
        confidence = "high"
    elif long_units >= Decimal(30):
        confidence = "medium"
    else:
        confidence = "low"
        limitations.append(f"长窗口净销量仅 {long_units} 件（<30），样本不足，置信度 low")
    if baseline == 0:
        limitations.append("窗口销量均为 0，预测基线为 0（可能缺货/未起量），需人工核实")
    if anomalies:
        limitations.append(f"逐日序列提示 {len(anomalies)} 条疑似异常（断货/促销峰值），需人工核实后才能作为事实")

    return SalesForecast(
        status="ok",
        reason=None,
        baseline_daily=baseline,
        low_daily=low,
        high_daily=high,
        half_width_pct=half_pct,
        trend=trend,
        trend_pct=trend_pct,
        confidence=confidence,
        short_window_days=short_days,
        short_units=short_units,
        rate_short=rate_short,
        long_window_days=long_days,
        long_units=long_units,
        rate_long=rate_long,
        anomalies=anomalies,
        anomalies_status=anomalies_status,
        assumptions=_base_assumptions(),
        limitations=tuple(limitations),
    )


def forecast_to_dict(forecast: SalesForecast) -> dict[str, Any]:
    """JSON 安全字典（页面展示 / 检查点持久化共用）。"""

    def s(value: Any) -> str | None:
        return str(value) if value is not None else None

    return {
        "status": forecast.status,
        "reason": forecast.reason,
        "baseline_daily": s(forecast.baseline_daily),
        "low_daily": s(forecast.low_daily),
        "high_daily": s(forecast.high_daily),
        "half_width_pct": s(forecast.half_width_pct),
        "trend": forecast.trend,
        "trend_pct": s(forecast.trend_pct),
        "confidence": forecast.confidence,
        "short_window_days": forecast.short_window_days,
        "short_units": s(forecast.short_units),
        "rate_short": s(forecast.rate_short),
        "long_window_days": forecast.long_window_days,
        "long_units": s(forecast.long_units),
        "rate_long": s(forecast.rate_long),
        "anomalies": [
            {"kind": a.kind, "start": a.start, "end": a.end, "value": a.value, "note": a.note}
            for a in forecast.anomalies
        ],
        "anomalies_status": forecast.anomalies_status,
        "assumptions": list(forecast.assumptions),
        "limitations": list(forecast.limitations),
    }


def forecast_from_dict(data: Mapping[str, Any]) -> SalesForecast:
    """从 JSON 字典还原（与 forecast_to_dict 对称）。"""

    def dec(value: Any) -> Decimal | None:
        return to_decimal(value) if value not in (None, "") else None

    anomalies = tuple(
        ForecastAnomaly(
            kind=str(a.get("kind") or ""),
            start=a.get("start"),
            end=a.get("end"),
            value=str(a.get("value") or ""),
            note=str(a.get("note") or ""),
        )
        for a in data.get("anomalies", [])
    )
    return SalesForecast(
        status=str(data.get("status") or "unknown"),
        reason=data.get("reason"),
        baseline_daily=dec(data.get("baseline_daily")),
        low_daily=dec(data.get("low_daily")),
        high_daily=dec(data.get("high_daily")),
        half_width_pct=dec(data.get("half_width_pct")),
        trend=str(data.get("trend") or "unknown"),
        trend_pct=dec(data.get("trend_pct")),
        confidence=str(data.get("confidence") or "low"),
        short_window_days=data.get("short_window_days"),
        short_units=dec(data.get("short_units")),
        rate_short=dec(data.get("rate_short")),
        long_window_days=data.get("long_window_days"),
        long_units=dec(data.get("long_units")),
        rate_long=dec(data.get("rate_long")),
        anomalies=anomalies,
        anomalies_status=str(data.get("anomalies_status") or "no_series"),
        assumptions=tuple(data.get("assumptions") or ()),
        limitations=tuple(data.get("limitations") or ()),
    )




def explain_forecast(forecast: SalesForecast) -> str:
    """确定性拼装解释：只复述预测数字与假设，不改变任何结论。"""
    if not forecast.ok:
        return f"销量预测未知：{forecast.reason or '数据不足'}；不输出数值，置信度 low。"
    parts = [
        f"销量预测基线 {forecast.baseline_daily} 件/天，区间 {forecast.low_daily}~{forecast.high_daily}"
        f"（半宽 ±{forecast.half_width_pct}%），趋势 {forecast.trend}，置信度 {forecast.confidence}。",
        f"依据：短窗口（{forecast.short_window_days or '—'}d）日均 {forecast.rate_short if forecast.rate_short is not None else '未知'}，"
        f"长窗口（{forecast.long_window_days or '—'}d）日均 {forecast.rate_long if forecast.rate_long is not None else '未知'}。",
    ]
    if forecast.anomalies:
        parts.append(
            f"逐日序列提示 {len(forecast.anomalies)} 条疑似异常（断货/促销峰值），仅作提示、需人工核实。"
        )
    return " ".join(parts)


__all__ = [
    "ForecastAnomaly",
    "SalesForecast",
    "explain_forecast",
    "forecast_sales",
    "forecast_to_dict",
    "forecast_from_dict",
]
