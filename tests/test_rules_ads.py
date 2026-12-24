from decimal import Decimal

import pytest

from src.domain.errors import DataMissingError
from src.rules.ads import AdDetailRow, aggregate_ad_rows, budget_cap, funnel_metrics


def test_acc033_funnel_metrics():
    m = funnel_metrics(impressions=10000, clicks=200, orders=20, spend_cents=10000, attributed_sales_cents=80000)
    assert m.spend == Decimal("100.00") and m.attributed_sales == Decimal("800.00")
    assert m.ctr_pct == Decimal("2.00")
    assert m.cpc == Decimal("0.50")
    assert m.cvr_pct == Decimal("10.00")
    assert m.acos_pct == Decimal("12.50")
    assert m.roas == Decimal("8.00")


def test_zero_denominators_return_none_not_zero_percent():
    m = funnel_metrics(impressions=0, clicks=0, orders=0, spend_cents=0, attributed_sales_cents=0)
    assert m.ctr_pct is None
    assert m.cpc is None
    assert m.cvr_pct is None
    assert m.acos_pct is None
    assert m.roas is None
    partial = funnel_metrics(impressions=1000, clicks=0, orders=0, spend_cents=0, attributed_sales_cents=0)
    assert partial.ctr_pct == Decimal("0.00")  # 分子为 0、分母非 0 是合法 0
    assert partial.cpc is None
    assert partial.cvr_pct is None
    assert partial.acos_pct is None
    assert partial.roas is None


def test_acc034_weighted_total_vs_row_mean():
    rows = [
        AdDetailRow(impressions=10000, clicks=200, orders=20, spend_cents=10000, attributed_sales_cents=80000, currency="USD", attribution_window_days=7),
        AdDetailRow(impressions=1000, clicks=50, orders=5, spend_cents=2500, attributed_sales_cents=5000, currency="USD", attribution_window_days=7),
    ]
    result = aggregate_ad_rows(rows)
    assert len(result.groups) == 1 and result.blocked == ()
    group = result.groups[0]
    assert group.currency == "USD" and group.attribution_window_days == 7 and group.row_count == 2
    assert group.metrics.spend_cents == 12500 and group.metrics.attributed_sales_cents == 85000
    assert group.metrics.acos_pct == Decimal("14.71")
    assert group.row_mean_acos_pct == Decimal("31.25")
    assert group.row_mean_acos_complete is True
    assert group.metrics.acos_pct != group.row_mean_acos_pct


def test_groups_split_by_window_and_currency_and_block_missing():
    rows = [
        AdDetailRow(10000, 200, 20, 10000, 80000, "USD", 7),
        AdDetailRow(5000, 100, 10, 5000, 30000, "USD", 14),
        AdDetailRow(3000, 60, 2, 7000, 0, "CNY", 7),
        AdDetailRow(2000, 40, 4, 1000, 20000, "CNY", 14),
        AdDetailRow(100, 1, 0, 100, 500, "USD", None),          # 缺归因窗口 → 阻断
        AdDetailRow(100, 1, 0, 100, 500, None, 7),               # 缺币种 → 阻断
        AdDetailRow(100, 1, 0, 100, 500, "", None),              # 同时缺失
    ]
    result = aggregate_ad_rows(rows)
    keys = [(g.currency, g.attribution_window_days) for g in result.groups]
    assert keys == [("CNY", 7), ("CNY", 14), ("USD", 7), ("USD", 14)]
    assert len(result.blocked) == 3
    by_index = {b.row_index: b.reasons for b in result.blocked}
    assert by_index[4] == ("missing_attribution_window",)
    assert by_index[5] == ("missing_currency",)
    assert by_index[6] == ("missing_currency", "missing_attribution_window")
    cny7 = next(g for g in result.groups if g.currency == "CNY" and g.attribution_window_days == 7)
    assert cny7.metrics.acos_pct is None  # 归因销售为 0 → 零分母 null
    assert cny7.metrics.roas == Decimal("0.00")  # 分母为花费（>0），归因销售为 0 时 ROAS 合法为 0
    usd7 = next(g for g in result.groups if g.currency == "USD" and g.attribution_window_days == 7)
    assert usd7.metrics.acos_pct == Decimal("12.50")  # 仅包含同币种同窗口的该行


def test_budget_cap_example_and_missing_inputs():
    cap = budget_cap(pre_ad_margin_rate_pct="30", attributed_sales="1000")
    assert cap.budget_cap == Decimal("300.00")
    assert "简化同口径假设" in cap.assumption
    with pytest.raises(DataMissingError):
        budget_cap(pre_ad_margin_rate_pct=None, attributed_sales="1000")
    with pytest.raises(DataMissingError):
        budget_cap(pre_ad_margin_rate_pct="30", attributed_sales=None)


def test_negative_counts_rejected():
    with pytest.raises(ValueError):
        funnel_metrics(impressions=-1, clicks=0, orders=0, spend_cents=0, attributed_sales_cents=0)
