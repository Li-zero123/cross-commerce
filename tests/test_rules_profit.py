from decimal import Decimal

import pytest

from src.domain.errors import DataMissingError
from src.rules.profit import (
    OrderFxEvidence,
    SkuContribution,
    aggregate_sku_contribution,
    build_profit_bridge,
    convert_cny_to_usd,
    resolve_order_fx,
    run_sensitivity,
)

_BASE = dict(
    price="1000", discount="50", refund="100",
    product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee="150",
)


def test_acc028_profit_bridge():
    bridge = build_profit_bridge(**_BASE)
    assert bridge.status == "OK"
    assert bridge.net_sales == Decimal("850.00")
    assert bridge.contribution_profit == Decimal("300.00")
    assert bridge.contribution_rate_pct == Decimal("35.29")
    assert bridge.contribution_rate_text == "35.29%"
    assert bridge.missing_cost_fields == ()


def test_missing_cost_is_incomplete_not_zero():
    bridge = build_profit_bridge(price="1000", discount="50", refund="100", product_cost="200", platform_fee="120", fulfillment_fee="80")
    assert bridge.status == "INCOMPLETE"
    assert bridge.contribution_profit is None
    assert bridge.contribution_rate_pct is None
    assert bridge.missing_cost_fields == ("ad_fee",)
    assert "ad_fee" in (bridge.note or "") and "按 0" in (bridge.note or "")


def test_non_positive_net_sales_returns_null_rate():
    bridge = build_profit_bridge(price="100", discount="50", refund="100", product_cost="10", platform_fee="5", fulfillment_fee="5", ad_fee="5")
    assert bridge.net_sales == Decimal("-50.00")
    assert bridge.status == "RATE_UNDEFINED"
    assert bridge.contribution_rate_pct is None
    assert "净销售 ≤ 0" in (bridge.note or "")


def test_acc029_fx_conversion_with_evidence():
    ok = convert_cny_to_usd("1400", "7", fx_source="订单保存汇率", fx_date="2026-11-19")
    assert ok.stop_code is None and ok.usd_amount == Decimal("200.00")
    assert ok.direction == "1 USD = rate CNY"
    assert ok.fx_source == "订单保存汇率" and ok.fx_date == "2026-11-19"
    weaker = convert_cny_to_usd("1400", "6.5", fx_source="订单保存汇率", fx_date="2026-11-19")
    assert weaker.usd_amount == Decimal("215.38")


@pytest.mark.parametrize(
    "kwargs,code",
    [
        ({"fx_source": None, "fx_date": "2026-11-19"}, "missing_fx_source"),
        ({"fx_source": " ", "fx_date": "2026-11-19"}, "missing_fx_source"),
        ({"fx_source": "订单保存汇率", "fx_date": None}, "missing_fx_date"),
        ({"fx_source": "订单保存汇率", "fx_date": "not-a-date"}, "missing_fx_date"),
    ],
)
def test_acc029_missing_fx_evidence_stops(kwargs, code):
    result = convert_cny_to_usd("1400", "7", **kwargs)
    assert result.stopped and result.stop_code == code
    assert result.usd_amount is None


def test_invalid_fx_rate_stops():
    assert convert_cny_to_usd("1400", None, fx_source="src", fx_date="2026-11-19").stop_code == "invalid_fx_rate"
    assert convert_cny_to_usd("1400", "0", fx_source="src", fx_date="2026-11-19").stop_code == "invalid_fx_rate"
    assert convert_cny_to_usd("1400", "-7", fx_source="src", fx_date="2026-11-19").stop_code == "invalid_fx_rate"


def test_order_fx_uses_saved_evidence_never_current_config():
    saved = OrderFxEvidence("SO-1", "USD", "CNY", "7.0", "2026-11-19", "订单保存汇率", "verified")
    ok = resolve_order_fx(saved, current_rate="7.12")
    assert ok.status == "OK" and ok.rate == Decimal("7.0")
    assert ok.used_current_config is False
    assert "未来汇率配置不改变历史订单" in (ok.note or "")

    missing = OrderFxEvidence("SO-2", "USD", "CNY", None, "2026-11-19", "order_economics", "missing")
    stopped = resolve_order_fx(missing, current_rate="7.12")
    assert stopped.status == "STOPPED" and stopped.stop_code == "missing_fx_evidence"
    assert stopped.used_current_config is False

    wrong_direction = OrderFxEvidence("SO-3", "CNY", "USD", "7.0", "2026-11-19", "src", "verified")
    assert resolve_order_fx(wrong_direction).stop_code == "invalid_fx_direction"


def test_acc030_multi_sku_weighted_total_not_row_mean():
    result = aggregate_sku_contribution([
        SkuContribution("A", "100", "10"),
        SkuContribution("B", "1000", "900"),
    ])
    assert result.status == "OK"
    assert result.total_net_sales == Decimal("1100.00")
    assert result.total_contribution == Decimal("910.00")
    assert result.contribution_rate_pct == Decimal("82.73")
    assert result.row_mean_rate_pct == Decimal("50.00")
    assert result.contribution_rate_pct != result.row_mean_rate_pct


def test_multi_sku_guards():
    mismatch = aggregate_sku_contribution([
        SkuContribution("A", "100", "10", currency="USD"),
        SkuContribution("B", "1000", "900", currency="CNY"),
    ])
    assert mismatch.status == "CURRENCY_MISMATCH" and mismatch.contribution_rate_pct is None
    incomplete = aggregate_sku_contribution([SkuContribution("A", "100", None)])
    assert incomplete.status == "INCOMPLETE" and incomplete.total_contribution is None
    undefined = aggregate_sku_contribution([
        SkuContribution("A", "0", "0"),
        SkuContribution("B", "1000", "100"),
    ])
    assert undefined.status == "RATE_UNDEFINED" and undefined.contribution_rate_pct is None
    with pytest.raises(ValueError):
        aggregate_sku_contribution([])


def test_acc032_sensitivity_single_factor_and_distinct_actions():
    rows = run_sensitivity(**_BASE, delta="50")
    assert [r.factor for r in rows] == ["refund", "ad_fee", "product_cost"]
    for row in rows:
        assert row.before_contribution == Decimal("300.00")
        assert row.after_contribution == Decimal("250.00")
        assert row.change == Decimal("-50.00")
        assert row.rate_before_pct == Decimal("35.29")
    by_factor = {r.factor: r for r in rows}
    # 退款 +50 会同时抬高退款扣减（净销售 850→800），贡献率 250/800=31.25%
    assert by_factor["refund"].rate_after_pct == Decimal("31.25")
    # 广告费 / 商品成本 +50 不改变净销售，贡献率 250/850=29.41%
    assert by_factor["ad_fee"].rate_after_pct == Decimal("29.41")
    assert by_factor["product_cost"].rate_after_pct == Decimal("29.41")
    assert len({r.action_owner for r in rows}) == 3
    assert len({r.responsibility_action for r in rows}) == 3


def test_sensitivity_requires_complete_base():
    with pytest.raises(DataMissingError):
        run_sensitivity(price="1000", discount="50", refund="100", product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee=None)
