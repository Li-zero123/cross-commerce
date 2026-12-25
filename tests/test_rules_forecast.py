"""销量预测（确定性基线）规则测试。"""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from src.rules.forecast import (
    MAX_HALF_WIDTH_PCT,
    forecast_from_dict,
    forecast_sales,
    forecast_to_dict,
)
from src.rules.replenishment import SalesWindow


def test_demo_windows_baseline_stable_high_confidence():
    fc = forecast_sales((SalesWindow(7, 28), SalesWindow(30, 120)))
    assert fc.status == "ok" and fc.ok
    assert fc.rate_short == Decimal("4.0000") and fc.rate_long == Decimal("4.0000")
    assert fc.baseline_daily == Decimal("4.0000")
    assert fc.trend == "stable" and fc.trend_pct == Decimal("0.0000")
    assert fc.half_width_pct == Decimal("10.0000")  # 偏离 0 → 下限 10%
    assert fc.low_daily == Decimal("3.6000") and fc.high_daily == Decimal("4.4000")
    assert fc.confidence == "high"
    assert fc.anomalies_status == "no_series" and fc.anomalies == ()
    assert any("确定性基线" in item for item in fc.limitations)


def test_trend_up_down_and_interval_uses_spread():
    up = forecast_sales((SalesWindow(7, 70), SalesWindow(30, 150)))
    assert up.rate_short == Decimal("10.0000") and up.rate_long == Decimal("5.0000")
    assert up.baseline_daily == Decimal("7.5000")
    assert up.trend == "up" and up.trend_pct == Decimal("100.0000")
    assert up.half_width_pct == Decimal("50.0000")  # 偏离 100% → 上限 50%
    assert up.low_daily == Decimal("3.7500") and up.high_daily == Decimal("11.2500")
    assert up.confidence == "medium"  # 长窗口 150 件 ≥ 100，但偏离 > 20% 不升 high

    down = forecast_sales((SalesWindow(7, 14), SalesWindow(30, 120)))
    assert down.trend == "down" and down.trend_pct == Decimal("-50.0000")
    assert down.baseline_daily == Decimal("3.0000")  # (2 + 4) / 2
    assert down.half_width_pct == Decimal("50.0000")


def test_single_long_window_low_confidence_and_unknown_marks():
    only_long = forecast_sales((SalesWindow(30, 120),))
    assert only_long.status == "ok"
    assert only_long.baseline_daily == Decimal("4.0000")
    assert only_long.trend == "unknown" and only_long.confidence == "low"
    assert only_long.half_width_pct == Decimal("25.0000")
    assert only_long.low_daily == Decimal("3.0000") and only_long.high_daily == Decimal("5.0000")

    short_missing = forecast_sales((SalesWindow(7, None), SalesWindow(30, 120)))
    assert short_missing.ok and short_missing.confidence == "low"
    assert short_missing.baseline_daily == Decimal("4.0000")

    long_missing = forecast_sales((SalesWindow(7, 28), SalesWindow(30, None)))
    assert long_missing.status == "unknown" and long_missing.baseline_daily is None
    assert long_missing.trend == "unknown" and long_missing.confidence == "low"
    assert "缺失" in (long_missing.reason or "")

    none = forecast_sales(None)
    assert none.status == "unknown" and none.baseline_daily is None
    assert forecast_sales(()).status == "unknown"


def test_small_sample_is_low_confidence_and_never_negative_interval():
    tiny = forecast_sales((SalesWindow(7, 2), SalesWindow(30, 2)))
    assert tiny.ok and tiny.confidence == "low"
    assert any("样本不足" in item for item in tiny.limitations)
    assert tiny.low_daily >= 0

    zero = forecast_sales((SalesWindow(7, 0), SalesWindow(30, 0)))
    assert zero.ok and zero.baseline_daily == Decimal("0.0000")
    assert zero.trend == "stable" and zero.trend_pct == Decimal("0.0000")
    assert zero.low_daily == 0 and zero.high_daily == 0
    assert any("销量均为 0" in item for item in zero.limitations)

    # 长窗口为 0 但短窗口 > 0：不除零，趋势标 up，半宽取上限
    revive = forecast_sales((SalesWindow(7, 7), SalesWindow(30, 0)))
    assert revive.ok and revive.trend == "up" and revive.trend_pct is None
    assert revive.half_width_pct == MAX_HALF_WIDTH_PCT


def test_anomalies_suspected_stockout_and_promo_spike_only_when_series_given():
    start = date(2026, 3, 1)
    series = []
    for i in range(30):
        units = 4
        if 10 <= i <= 14:
            units = 0  # 连续 5 天 0 → 疑似断货
        if i == 20:
            units = 40  # 单日远超中位数 → 疑似促销峰值
        series.append(((start + timedelta(days=i)).isoformat(), units))
    fc = forecast_sales((SalesWindow(7, 28), SalesWindow(30, 120)), daily_units=series)
    assert fc.anomalies_status == "ok"
    kinds = [a.kind for a in fc.anomalies]
    assert kinds.count("suspected_stockout") == 1
    assert kinds.count("suspected_promo_spike") == 1
    stock = next(a for a in fc.anomalies if a.kind == "suspected_stockout")
    assert "连续 5 天" in stock.value and stock.start == (start + timedelta(days=10)).isoformat()
    assert any("疑似异常" in item for item in fc.limitations)

    # 两个 0 天不构成断货
    short_zero = [((start + timedelta(days=i)).isoformat(), 0 if i in (0, 1) else 4) for i in range(30)]
    fc2 = forecast_sales((SalesWindow(7, 28), SalesWindow(30, 120)), daily_units=short_zero)
    assert [a.kind for a in fc2.anomalies].count("suspected_stockout") == 0


def test_forecast_dict_roundtrip():
    series = [("2026-03-01", 4), ("2026-03-02", 4), ("2026-03-03", 0), ("2026-03-04", 0), ("2026-03-05", 0), ("2026-03-06", 40)]
    fc = forecast_sales((SalesWindow(7, 28), SalesWindow(30, 120)), daily_units=series)
    restored = forecast_from_dict(forecast_to_dict(fc))
    assert restored == fc


def test_invalid_window_days_raises():
    with pytest.raises(ValueError):
        forecast_sales((SalesWindow(0, 10),))
