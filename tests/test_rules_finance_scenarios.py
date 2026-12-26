"""财务场景规则补齐测试（FR-043/044/046/050/051/052/053）。"""
from decimal import Decimal

from src.agents.finance import FinanceAgent
from src.rules.finance_scenarios import (
    REFUND_TYPES,
    assess_refund_cost_reversal,
    build_fee_dispute_evidence,
    classroom_sensitivity_from_result,
    reconcile_classroom,
    result_priorities,
    run_classroom_profit,
)
from src.rules.profit import SkuContribution


def _classroom(**overrides):
    params = {
        "price": "1000", "discount": "50", "refund": "100",
        "cogs_cny": "1400", "fx_rate": "7",
        "fx_date": "2026-01-01", "fx_source": "ERP历史汇率证据",
        "platform_fee": "120", "fulfillment_fee": "80", "ad_fee": "150",
    }
    params.update(overrides)
    return run_classroom_profit(**params)


def test_classroom_profit_bridge_and_fx_direction_fr043_fr044():
    result = _classroom()
    assert result.status == "OK"
    assert result.usd_cost == Decimal("200.00")
    assert result.fx_direction == "1 USD = rate CNY"
    assert result.bridge.net_sales == Decimal("850.00")
    assert result.bridge.contribution_profit == Decimal("300.00")
    assert result.bridge.contribution_rate_pct == Decimal("35.29")
    assert len(result.fee_scope) == 6
    assert any(item.status == "未知" for item in result.fee_scope)

    changed = _classroom(fx_rate="6.5")
    assert changed.usd_cost == Decimal("215.38")
    assert changed.bridge.contribution_profit == Decimal("284.62")
    assert changed.bridge.contribution_profit - result.bridge.contribution_profit == Decimal("-15.38")


def test_classroom_stops_on_missing_fx_source_or_date_fr044():
    for overrides in ({"fx_source": ""}, {"fx_date": ""}, {"fx_rate": "0"}):
        result = _classroom(**overrides)
        assert result.status == "STOPPED"
        assert result.bridge is None
        assert "停止" in (result.stop_reason or "")


def test_classroom_sensitivity_adjustable_delta_fr053():
    base = _classroom()
    s50 = classroom_sensitivity_from_result(base, delta="50")
    assert s50["status"] == "OK"
    assert [str(r.after_contribution) for r in s50["rows"]] == ["250.00", "250.00", "250.00"]
    assert len({r.action_owner for r in s50["rows"]}) == 3
    s100 = classroom_sensitivity_from_result(base, delta="100")
    assert [str(r.after_contribution) for r in s100["rows"]] == ["200.00", "200.00", "200.00"]
    assert classroom_sensitivity_from_result(base, delta="0")["status"] == "UNAVAILABLE"
    assert classroom_sensitivity_from_result(_classroom(fx_source=""), delta="50")["status"] == "UNAVAILABLE"


def test_multi_sku_aggregation_fr046_via_agent():
    agent = FinanceAgent()
    agg = agent.aggregate_multi_sku((
        SkuContribution("A", "100", "10"),
        SkuContribution("B", "1000", "900"),
    ))
    assert agg.status == "OK"
    assert agg.total_contribution == Decimal("910")
    assert agg.total_net_sales == Decimal("1100")
    assert agg.contribution_rate_pct == Decimal("82.73")
    assert agg.row_mean_rate_pct == Decimal("50.00")
    incomplete = agent.aggregate_multi_sku((
        SkuContribution("A", "100", "10", complete=True),
        SkuContribution("B", "1000", "900", complete=False),
    ))
    assert incomplete.status == "INCOMPLETE" and incomplete.contribution_rate_pct is None


def test_difference_priority_dimensions_fr050():
    agent = FinanceAgent()
    res = reconcile_classroom(order_sn="SO-1", expected="1000", actuals=["900"])["result"]
    priorities = agent.difference_priorities(res)
    p = priorities[("SO-1", "difference")]
    assert p.impact_scale.startswith("大额")
    assert p.evidence_completeness.startswith("部分")
    assert p.resolution_deadline.startswith("本期")
    assert p.actionability == 3
    assert p.sort_key[0] == Decimal("-100.00")


def test_fee_dispute_evidence_missing_rate_version_fr051():
    res = reconcile_classroom(order_sn="SO-1", expected="100", actuals=["95"])["result"]
    pending = build_fee_dispute_evidence(res.differences)
    assert pending.status == "待核对"
    assert pending.fee_rate_version is None
    assert pending.items[0]["费率版本"] == "缺失（待核对）"
    assert "不认定平台收费错误" in "".join(pending.notes)
    assert set(("交易 ID", "费用类型", "日期与金额", "适用地区", "商品规格", "费率版本", "计算差额", "附件", "责任人")).issubset(pending.fields)

    ready = build_fee_dispute_evidence(res.differences, fee_rate_version="v2026.01", region="US", owner="财务")
    assert ready.status == "证据清单已生成"
    assert ready.items[0]["费率版本"] == "v2026.01"
    assert "未认定平台收费错误" in "".join(ready.notes)


def test_refund_cost_reversal_requires_evidence_fr052():
    agent = FinanceAgent()
    for rtype in REFUND_TYPES:
        pending = agent.assess_refund_cost_reversal(rtype)
        assert pending.status == "待补证据"
        assert "不自动冲回" in pending.note
    resell_ok = agent.assess_refund_cost_reversal("退回可售", inspection_record="QC-1", disposition_record="IN-1")
    assert resell_ok.status == "不自动冲回"
    no_return_ok = agent.assess_refund_cost_reversal(
        "仅退款不退货", disposition_record="NO-INBOUND-1", cost_reversal_evidence="COST-ADJ-1"
    )
    assert no_return_ok.status == "有依据可评估"
    unknown = agent.assess_refund_cost_reversal("未知类型")
    assert unknown.status == "待补证据"


def test_classroom_reconciliation_row_inflation_and_priorities_fr048_fr049():
    payload = reconcile_classroom(
        order_sn="SO-CLASS-001", expected="100", actuals=["95", "3"],
        fee_rate_version=None,
    )
    res = payload["result"]
    assert len(res.row_inflated) == 1
    assert str(res.row_inflated[0].diff) == "2.00"
    assert ("SO-CLASS-001", "row_inflated") in payload["priorities"]
    assert payload["dispute"].status == "待核对"
    assert result_priorities(res) == payload["priorities"]

    matched = reconcile_classroom(order_sn="SO-CLASS-002", expected="100", actuals=["100"])
    assert matched["result"].amount_matched == 1
    assert matched["dispute"].status == "无差异"
