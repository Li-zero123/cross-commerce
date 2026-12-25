from decimal import Decimal

import pytest

from src.rules.finance_profit import (
    CALIBER_DEFINITIONS,
    CALIBER_VERSION,
    build_classroom_fee_scope,
    build_summary_fee_scope,
    compare_report_caliber,
    evaluate_order_economics,
    sensitivity_from_summary,
    summarize_profit,
)
from src.rules.profit import build_profit_bridge


def _order(
    sn: str = "SO-1",
    *,
    gross: int = 10000,
    refund: int = 0,
    fee: int = 1000,
    cogs: int = 7000,
    fx: object = "7.0",
    settlement: int | None = None,
    status: str = "已完成",
    refund_status: str = "无",
    payment: str = "已支付",
    currency: str = "USD",
    with_econ: bool = True,
    order_time: str = "2026-01-10 10:00:00",
    items: list | None = None,
) -> dict:
    order: dict = {
        "id": abs(hash(sn)) % 1000000,
        "order_sn": sn,
        "order_time": order_time,
        "currency": currency,
        "status_text": status,
        "payment_status": payment,
        "refund_status": refund_status,
        "item_list": items if items is not None else [{"sku": "SKU-A", "quantity": 1}],
    }
    if with_econ:
        econ = {
            "order_sn": sn,
            "gross_cents": gross,
            "refund_cents": refund,
            "fee_cents": fee,
            "settlement_cents": gross - fee - refund if settlement is None else settlement,
            "cogs_cny_cents": cogs,
            "fx_cny_per_usd": fx,
        }
        order["economics"] = econ
    return order


def test_evaluate_bridge_and_fee_scope_real_shape():
    r = evaluate_order_economics(_order(gross=2056, fee=308, cogs=3900, fx="6.6674"))
    assert r.status == "OK" and r.stop_code is None
    assert r.gross == Decimal("20.56") and r.fee == Decimal("3.08") and r.refund == Decimal("0.00")
    assert r.net_sales == Decimal("20.56")
    assert r.cogs_usd_display == Decimal("5.85")
    assert r.contribution_display == Decimal("11.63")
    assert r.contribution_rate_pct == Decimal("56.57")
    assert r.fx_date == "2026-01-10" and r.fx_source == "order_economics"
    assert r.settlement_identity_ok is True and r.settlement_identity_diff == Decimal("0.00")
    scope = {i.item: i for i in r.fee_scope}
    assert scope["商品成本（COGS）"].status == "已扣"
    assert scope["平台费 + 履约费"].status == "已扣（合并）"
    assert scope["平台费 + 履约费"].amount == Decimal("3.08")
    assert scope["退款"].status == "未扣"
    assert scope["广告费"].status == "未扣" and scope["广告费"].amount is None
    assert "不摊入" in scope["广告费"].note
    assert scope["头程与管理费"].status == "未知" and scope["头程与管理费"].amount is None


def test_missing_economics_is_not_zero_cost():
    r = evaluate_order_economics(_order(sn="M1", with_econ=False))
    assert r.status == "MISSING_ECONOMICS" and r.stop_code == "missing_economics"
    assert r.contribution_profit is None and r.cogs_usd is None and r.fee_scope == ()
    assert "不按 0" in (r.note or "")
    broken = _order(sn="M2")
    del broken["economics"]["fee_cents"]
    r2 = evaluate_order_economics(broken)
    assert r2.status == "MISSING_ECONOMICS" and r2.stop_code == "missing_economics_fields"
    assert "fee_cents" in r2.missing_fields and r2.contribution_profit is None


def test_cost_zero_with_positive_gross_is_cost_missing_not_zero():
    r = evaluate_order_economics(_order(sn="C0", gross=10000, cogs=0))
    assert r.status == "COST_MISSING" and r.stop_code == "missing_cost"
    assert r.contribution_profit is None and r.contribution_rate_pct is None
    assert "不按 0 成本" in (r.note or "")


def test_fx_missing_or_history_missing_stops():
    no_fx = evaluate_order_economics(_order(sn="F1", fx=None))
    assert no_fx.status == "FX_STOPPED" and no_fx.stop_code == "missing_fx_rate"
    assert no_fx.contribution_profit is None and no_fx.contribution_rate_pct is None
    assert "不默认按 1" in (no_fx.note or "") and "当前/未来配置" in (no_fx.note or "")
    zero_fx = evaluate_order_economics(_order(sn="F2", fx="0"))
    assert zero_fx.stop_code == "missing_fx_rate"
    hist_missing = evaluate_order_economics(
        _order(sn="F3"),
        fx_history={"evidence_status": "missing", "rate": None, "date": "2026-01-10"},
    )
    assert hist_missing.status == "FX_STOPPED" and hist_missing.stop_code == "missing_fx_evidence"
    assert "不用当前/未来配置回填" in (hist_missing.note or "")
    wrong_dir = evaluate_order_economics(
        _order(sn="F4"),
        fx_history={"evidence_status": "matched", "rate": "7.0", "base_currency": "CNY", "quote_currency": "USD"},
    )
    assert wrong_dir.stop_code == "invalid_fx_direction"
    eur = evaluate_order_economics(_order(sn="F5", currency="EUR"))
    assert eur.status == "FX_STOPPED" and eur.stop_code == "unsupported_currency"


def test_fx_history_rescues_missing_economics_fx_and_flags_mismatch():
    rescued = evaluate_order_economics(
        _order(sn="F6", fx=None),
        fx_history={
            "evidence_status": "matched", "rate": "7.0", "date": "2026-01-10",
            "base_currency": "USD", "quote_currency": "CNY", "source": "order_economics",
        },
    )
    assert rescued.status == "OK" and rescued.fx_rate == Decimal("7.0")
    assert "使用 /exchange-rates/history 保存汇率" in (rescued.note or "")
    mismatch = evaluate_order_economics(
        _order(sn="F7", fx="7.0"),
        fx_history={"evidence_status": "matched", "rate": "6.9", "date": "2026-01-10", "source": "order_economics"},
    )
    assert mismatch.status == "OK" and mismatch.fx_rate == Decimal("7.0")
    assert "不一致" in (mismatch.note or "") and mismatch.fx_evidence_status == "matched"


def test_refund_cancelled_unpaid_classification_and_summary():
    ok = evaluate_order_economics(_order(sn="S1", gross=10000, fee=1000, cogs=7000))
    refund = evaluate_order_economics(_order(
        sn="S2", gross=4998, refund=4998, fee=29, cogs=0, status="已退款", refund_status="已退款",
    ))
    cancelled = evaluate_order_economics(_order(sn="S3", gross=0, fee=0, cogs=0, status="已取消"))
    unpaid = evaluate_order_economics(_order(sn="S4", gross=0, fee=0, cogs=0, status="待付款", payment="待支付"))
    assert ok.status == "OK" and refund.status == "REFUND"
    assert refund.contribution_display == Decimal("-0.29") and refund.contribution_rate_pct is None
    assert cancelled.status == "CANCELLED" and cancelled.contribution_profit is None
    assert unpaid.status == "UNPAID" and unpaid.contribution_profit is None

    summary = summarize_profit([ok, refund, cancelled, unpaid])
    assert summary.status == "OK"
    assert summary.included_orders == 2 and summary.included_refund_orders == 1
    assert summary.excluded_counts == {"CANCELLED": 1, "UNPAID": 1}
    assert summary.gross == Decimal("149.98") and summary.refund == Decimal("49.98")
    assert summary.net_sales == Decimal("100.00")
    assert summary.fee == Decimal("10.29")
    assert summary.contribution_profit == Decimal("79.71")
    assert summary.contribution_rate_pct == Decimal("79.71")


def test_summary_high_precision_aggregation_fr045():
    # 每单 10.05 CNY ÷ 7 = 1.435714...；逐单先舍入 1.44 × 2 = 2.88，高精度累加后舍入 = 2.87
    o1 = evaluate_order_economics(_order(sn="P1", gross=10000, fee=0, cogs=1005, fx="7"))
    o2 = evaluate_order_economics(_order(sn="P2", gross=10000, fee=0, cogs=1005, fx="7"))
    assert o1.cogs_usd_display == Decimal("1.44") and o2.cogs_usd_display == Decimal("1.44")
    summary = summarize_profit([o1, o2])
    assert summary.cogs_usd == Decimal("2.87")  # 与 ERP 报表「先累加后舍入」一致
    assert summary.contribution_profit == Decimal("197.13")
    assert summary.contribution_rate_pct == Decimal("98.56")


def test_summary_edge_statuses():
    no_data = summarize_profit([evaluate_order_economics(_order(sn="N1", with_econ=False))])
    assert no_data.status == "NO_DATA" and no_data.contribution_profit is None
    assert "不输出 0 或 0%" in (no_data.notes[0] or "")

    mixed = summarize_profit([
        evaluate_order_economics(_order(sn="X1", currency="USD")),
        evaluate_order_economics(_order(sn="X2", currency="CNY", gross=0, fee=0, cogs=0)),
    ])
    assert mixed.status == "MIXED_CURRENCY" and mixed.gross is None
    assert "不同币种不可合并" in (mixed.notes[0] or "")

    rate_undefined = summarize_profit([
        evaluate_order_economics(_order(sn="Z1", gross=10000, fee=1000, cogs=0, status="已完成")),
    ])
    assert rate_undefined.status == "NO_DATA"  # cogs=0 且毛额>0 → COST_MISSING
    negative = summarize_profit([
        evaluate_order_economics(_order(sn="Z2", gross=0, fee=100, cogs=0, status="已完成")),
    ])
    assert negative.status == "RATE_UNDEFINED" and negative.contribution_rate_pct is None
    assert negative.contribution_profit == Decimal("-1.00")


def test_sensitivity_from_summary():
    summary = summarize_profit([
        evaluate_order_economics(_order(sn="A", gross=10000, fee=1000, cogs=7000)),
        evaluate_order_economics(_order(sn="B", gross=5000, fee=500, cogs=3500)),
    ])
    assert summary.net_sales == Decimal("150.00") and summary.contribution_profit == Decimal("120.00")
    sens = sensitivity_from_summary(summary, delta="50")
    assert sens.status == "OK" and sens.delta == Decimal("50")
    by_factor = {r.factor: r for r in sens.rows}
    assert list(by_factor) == ["refund", "ad_fee", "product_cost"]
    for row in sens.rows:
        assert row.before_contribution == Decimal("120.00")
        assert row.after_contribution == Decimal("70.00")
        assert row.change == Decimal("-50.00")
        assert row.rate_before_pct == Decimal("80.00")
    assert by_factor["refund"].rate_after_pct == Decimal("70.00")  # 70 / 100
    assert by_factor["ad_fee"].rate_after_pct == Decimal("46.67")  # 70 / 150
    assert by_factor["product_cost"].rate_after_pct == Decimal("46.67")
    assert len({r.action_owner for r in sens.rows}) == 3
    assert len({r.responsibility_action for r in sens.rows}) == 3

    unavailable = sensitivity_from_summary(summarize_profit([]), delta="50")
    assert unavailable.status == "UNAVAILABLE" and unavailable.rows == ()
    assert sensitivity_from_summary(summary, delta="0").status == "UNAVAILABLE"


def test_report_caliber_comparison_match_diff_and_unavailable():
    orders = [
        _order(sn="R1", gross=10000, fee=1000, cogs=7000),
        _order(sn="R2", gross=5000, fee=500, cogs=3500),
        _order(sn="R3", gross=4000, refund=4000, fee=0, cogs=0, status="已退款", refund_status="已退款"),
        _order(sn="R4", with_econ=False),
    ]
    results = [evaluate_order_economics(o) for o in orders]
    summary = summarize_profit(results)
    assert summary.settlement == Decimal("135.00")
    payload = {
        "source_count": 4,
        "metrics": [
            ["净结算（USD）", "135.00", "含退款与平台费用"],
            ["平台费用（USD）", "15.00", "逐单费用"],
            ["售出成本（USD）", "15.00", "采购成本按逐单汇率折算"],
            ["贡献利润（USD）", "120.00", "未扣广告、头程和管理费；缺明细 1 单"],
        ],
    }
    match = compare_report_caliber(payload, results, summary=summary)
    assert match.status == "MATCH"
    assert match.report_contribution == Decimal("120.00") and match.computed_contribution == Decimal("120.00")
    assert match.delta_contribution == Decimal("0.00")
    assert match.excluded_from_comparison == {"MISSING_ECONOMICS": 1}
    assert match.missing_note == "未扣广告、头程和管理费；缺明细 1 单"
    assert any("缺明细 1 单" in n for n in match.notes)

    diff_payload = {
        "source_count": 4,
        "metrics": [["净结算（USD）", "135.00", ""], ["贡献利润（USD）", "130.00", "未扣广告、头程和管理费；缺明细 1 单"]],
    }
    diff = compare_report_caliber(diff_payload, results, summary=summary)
    assert diff.status == "DIFF" and diff.delta_contribution == Decimal("10.00")
    assert any("不认定平台错误" in n for n in diff.notes)

    none_cmp = compare_report_caliber(None, results, summary=summary)
    assert none_cmp.status == "UNAVAILABLE" and none_cmp.computed_contribution == Decimal("120.00")
    no_orders = compare_report_caliber(payload, [], summary=summarize_profit([]))
    assert no_orders.status == "UNAVAILABLE"


def test_caliber_definitions_and_classroom_scope():
    assert len(CALIBER_DEFINITIONS) == 4
    assert [c.code for c in CALIBER_DEFINITIONS] == ["order_amount", "net_receipt", "contribution_profit", "settlement"]
    names = " ".join(c.name for c in CALIBER_DEFINITIONS)
    assert "订单额" in names and "净实收" in names and "贡献利润" in names and "结算" in names
    assert CALIBER_VERSION.startswith("fin-caliber-")

    bridge = build_profit_bridge(
        price="1000", discount="50", refund="100",
        product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee="150",
    )
    scope = {i.item: i for i in build_classroom_fee_scope(bridge)}
    assert scope["平台费"].status == "已扣" and scope["平台费"].amount == Decimal("120.00")
    assert scope["履约费"].status == "已扣" and scope["履约费"].amount == Decimal("80.00")
    assert scope["广告费"].status == "已扣" and scope["广告费"].amount == Decimal("150.00")
    assert scope["退款"].status == "已扣"
    assert scope["头程与管理费"].status == "未知"

    summary_scope = {i.item: i for i in build_summary_fee_scope(summarize_profit([]))}
    assert summary_scope == {}


def test_settlement_identity_failure_is_flagged_not_blocking():
    r = evaluate_order_economics(_order(sn="ID1", gross=2056, fee=308, settlement=1800, cogs=3900, fx="6.6674"))
    assert r.status == "OK"
    assert r.settlement_identity_ok is False
    assert r.settlement_identity_diff == Decimal("0.52")
    assert "结算恒等式不符" in (r.note or "")
    assert r.contribution_profit is not None


def test_fx_history_none_uses_economics_fx_without_extra_note():
    r = evaluate_order_economics(_order(sn="NF", fx="7.1151"))
    assert r.status == "OK" and r.fx_rate == Decimal("7.1151")
    assert r.fx_date == "2026-01-10" and r.fx_evidence_status is None
    assert not r.note or "历史汇率" not in r.note
