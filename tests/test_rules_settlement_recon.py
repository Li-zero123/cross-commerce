from decimal import Decimal

from src.rules.finance_profit import evaluate_order_economics
from src.rules.settlement_recon import (
    assess_payment,
    receivable_from_erp,
    reconcile_settlement,
)


def _order(
    sn: str,
    *,
    gross: int = 10000,
    refund: int = 0,
    fee: int = 100,
    cogs: int = 700,
    status: str = "已完成",
    refund_status: str = "无",
    payment: str = "已支付",
    with_econ: bool = True,
    order_time: str = "2026-01-05 10:00:00",
    currency: str = "USD",
) -> dict:
    order: dict = {
        "id": abs(hash(sn)) % 1000000,
        "order_sn": sn,
        "order_time": order_time,
        "currency": currency,
        "status_text": status,
        "payment_status": payment,
        "refund_status": refund_status,
    }
    if with_econ:
        order["economics"] = {
            "order_sn": sn,
            "gross_cents": gross,
            "refund_cents": refund,
            "fee_cents": fee,
            "settlement_cents": gross - fee - refund,
            "cogs_cny_cents": cogs,
            "fx_cny_per_usd": 7.0,
        }
    return order


def _ar(
    rid: int,
    sn: str,
    due: object,
    *,
    currency: str = "USD",
    ev: str | None = "verified",
    paid: object = "100.00",
    reversed_amount: object = "0.00",
    bal: object = "0.00",
    vouchers: list | None = None,
) -> dict:
    return {
        "id": rid,
        "source_resource": "sales-orders",
        "order_sn": sn,
        "counterparty": "Buyer",
        "currency": currency,
        "ordered_amount": due,
        "due_amount": due,
        "recorded_paid": paid,
        "reversed_amount": reversed_amount,
        "balance": bal,
        "evidence_status": ev,
        "voucher_ids": vouchers if vouchers is not None else [rid],
        "order_status": "已完成",
    }


def test_positive_and_negative_difference_direction_and_sorting():
    orders = [_order("O1", gross=10000), _order("O2", gross=5000)]
    recs = {
        "O1": [_ar(1, "O1", "95.00", ev="mismatch", paid=None, bal=None)],
        "O2": [_ar(2, "O2", "52.00", ev="mismatch", paid=None, bal=None)],
    }
    res = reconcile_settlement(orders, recs)
    assert res.compared_orders == 2 and res.amount_matched == 0
    assert [(d.order_sn, d.diff, d.diff_direction) for d in res.differences] == [
        ("O1", Decimal("5.00"), "应收少记"),
        ("O2", Decimal("-2.00"), "应收多记"),
    ]
    for row in res.differences:
        assert row.category == "hypothesis" and row.classification == "difference"
        assert "不认定平台收费错误" in row.hypothesis and "待验证" in row.hypothesis
        assert row.actual_record_ids and row.voucher_ids and row.next_step
        assert row.match_key == f"{row.order_sn}|sale|USD|2026-01"
        assert row.period == "2026-01"
    assert res.exposure_by_currency == {"USD": Decimal("7.00")}
    assert any("不是银行到账核对" in n for n in res.notes)


def test_matched_rows_payment_verification_never_implies_received():
    orders = [_order("M1"), _order("M2"), _order("M3"), _order("M4"), _order("M5")]
    recs = {
        "M1": [_ar(11, "M1", "100.00", paid="100.00", bal="0.00", ev="verified")],
        "M2": [_ar(12, "M2", "100.00", paid=None, bal=None, ev="mismatch")],
        "M3": [_ar(13, "M3", "100.00", paid=None, bal=None, ev="verified")],
        "M4": [_ar(14, "M4", "100.00", paid="40.00", bal="60.00", ev="verified")],
        "M5": [_ar(15, "M5", "100.00", paid="100.00", bal="0.00", reversed_amount="5.00", ev="verified")],
    }
    res = reconcile_settlement(orders, recs)
    assert res.amount_matched == 5 and res.differences == ()
    assert res.amount_matched_evidence_verified == 4
    by_sn = {m.order_sn: m for m in res.matched_rows}
    assert by_sn["M1"].category == "confirmed" and by_sn["M1"].verification == "已结清（记录口径）"
    assert "仍需凭证" in by_sn["M1"].verification_note
    assert by_sn["M2"].classification == "matched" and by_sn["M2"].verification == "待核实"
    assert "mismatch" in by_sn["M2"].verification_note and "不能认定已收款" in by_sn["M2"].verification_note
    assert by_sn["M3"].verification == "待核实" and "不能确认已收款" in by_sn["M3"].verification_note
    assert by_sn["M4"].verification == "存在未结余额" and "不等于银行未到账" in by_sn["M4"].verification_note
    assert "冲销≠退款" in by_sn["M5"].verification_note
    assert by_sn["M1"].evidence_status == "verified"


def test_assess_payment_direct():
    label, note = assess_payment(receivable_from_erp(_ar(1, "X", "10.00", ev=None, paid=None, bal=None)))
    assert label == "待核实" and "evidence_status 缺失" in note
    label2, note2 = assess_payment(receivable_from_erp(_ar(2, "Y", "10.00", ev="legacy_unverified", paid=None, bal=None)))
    assert label2 == "待核实" and "legacy_unverified" in note2


def test_missing_actual_and_unmatched_actual_two_directions():
    orders = [_order("O1", gross=10000)]
    res = reconcile_settlement(
        orders,
        {"O1": []},
        extra_receivables=[_ar(99, "EXT-1", "30.00", ev="verified", paid=None, bal=None)],
    )
    assert res.amount_matched == 0 and res.differences == ()
    ue = res.unmatched_expected[0]
    assert ue.order_sn == "O1" and ue.classification == "missing_actual"
    assert ue.expected_amount == Decimal("100.00") and ue.actual_amount is None and ue.diff is None
    assert ue.exposure_amount == Decimal("100.00")
    assert "有预期无结算" in ue.hypothesis and "不认定平台漏记" in ue.hypothesis
    ua = res.unmatched_actual[0]
    assert ua.order_sn == "EXT-1" and ua.classification == "missing_expected"
    assert ua.expected_amount is None and ua.actual_amount == Decimal("30.00") and ua.diff is None
    assert "有结算无预期" in ua.hypothesis
    for keyword in ("费用补扣", "跨期", "数据同步遗漏", "其他业务收入"):
        assert keyword in ua.hypothesis
    assert "不认定平台多记" in ua.hypothesis
    assert "unknown" == ua.period
    assert res.exposure_by_currency == {"USD": Decimal("130.00")}
    assert res.compared_orders == 1


def test_row_inflation_is_isolated_not_netted():
    orders = [_order("DUP", gross=10000)]
    recs = {"DUP": [_ar(1, "DUP", "60.00"), _ar(2, "DUP", "40.00")]}
    res = reconcile_settlement(orders, recs)
    assert res.amount_matched == 0 and res.differences == ()
    row = res.row_inflated[0]
    assert row.classification == "row_inflated" and row.actual_row_count == 2
    assert row.actual_record_ids == ("1", "2")
    assert row.actual_amount == Decimal("100.00") and row.diff == Decimal("0.00")
    assert "不直接以合计差额" in row.hypothesis
    assert any("一单多条" in n for n in res.notes)
    assert res.exposure_by_currency.get("USD", Decimal("0")) == Decimal("0.00")


def test_currency_mismatch_pending_amount_and_receivable_error():
    orders = [_order("CCY"), _order("NODUE"), _order("ERR")]
    recs = {
        "CCY": [_ar(1, "CCY", "100.00", currency="CNY")],
        "NODUE": [_ar(2, "NODUE", None)],
    }
    res = reconcile_settlement(
        orders, recs, receivable_errors={"ERR": "ERPValidationError: timeout"},
    )
    assert res.amount_matched == 0 and res.differences == ()
    ccy = res.currency_mismatch[0]
    assert ccy.order_sn == "CCY" and ccy.classification == "currency_mismatch" and ccy.diff is None
    assert "币种不一致" in ccy.hypothesis
    pending_by_sn = {p.order_sn: p for p in res.pending_evidence}
    nodue = pending_by_sn["NODUE"]
    assert nodue.classification == "pending_actual_amount"
    assert nodue.actual_amount is None and nodue.exposure_amount == Decimal("100.00")
    err = pending_by_sn["ERR"]
    assert err.classification == "pending_evidence" and "不代表缺失" in err.hypothesis
    assert "应收查询失败 1 单" in " ".join(res.notes)


def test_refund_orders_diverted_and_checked_against_return_view():
    orders = [
        _order("R1", gross=4000, refund=4000, fee=200, cogs=0, status="已退款", refund_status="已退款"),
        _order("R2", gross=4000, refund=4000, fee=200, cogs=0, status="已退款", refund_status="已退款"),
        _order("R3", gross=4000, refund=4000, fee=200, cogs=0, status="已退款", refund_status="已退款"),
    ]
    recs = {
        "R1": [_ar(1, "R1", "40.00", ev="mismatch", paid=None, bal=None)],
        "R2": [_ar(2, "R2", "40.00", ev="mismatch", paid=None, bal=None)],
        "R3": [_ar(3, "R3", "40.00", ev="mismatch", paid=None, bal=None)],
    }
    returns = {
        str(orders[0]["id"]): [{"return_no": "RMA-1", "state": "refunded", "refund_amount": "40.00",
                                 "refund_view": {"actual": {"amount": "40.00"}, "evidence_status": "matched"}}],
        str(orders[1]["id"]): [{"return_no": "RMA-2", "state": "refunded", "refund_amount": "35.00",
                                 "refund_view": {"actual": {"amount": "35.00"}, "evidence_status": "matched"}}],
    }
    res = reconcile_settlement(orders, recs, returns_by_order_id=returns)
    assert res.sale_expectations == 0 and res.refund_orders == 3
    assert res.differences == () and res.unmatched_expected == () and res.amount_matched == 0
    assert res.compared_orders == 0 and res.refund_checks and len(res.refund_checks) == 3
    by_sn = {r.order_sn: r for r in res.refund_checks}
    assert by_sn["R1"].check_status == "matched" and by_sn["R1"].refund_view_actual == Decimal("40.00")
    assert by_sn["R1"].return_no == "RMA-1" and by_sn["R1"].ar_due_amount == Decimal("40.00")
    assert "不自动冲回" in by_sn["R1"].note
    assert by_sn["R2"].check_status == "difference" and "≠" in by_sn["R2"].note
    assert by_sn["R3"].check_status == "pending_evidence"
    assert "未取到退货单" in by_sn["R3"].note and "不自动冲回" in by_sn["R3"].note
    assert any("退款单（refund_cents > 0 或已退款）从主对账分流" in n for n in res.notes)


def test_missing_economics_is_unpriced_not_zero_expected():
    orders = [_order("UNP", with_econ=False), _order("OK1")]
    recs = {"UNP": [_ar(1, "UNP", "257.00")], "OK1": [_ar(2, "OK1", "100.00", paid="100.00", bal="0.00")]}
    res = reconcile_settlement(orders, recs)
    assert res.unpriced_orders == 1 and res.total_orders == 2
    assert res.compared_orders == 1 and res.amount_matched == 1
    assert res.differences == () and res.unmatched_expected == () and res.unmatched_actual == ()
    unpriced = res.unpriced[0]
    assert unpriced.order_sn == "UNP" and unpriced.ar_due_amount == Decimal("257.00")
    assert "缺 economics" in unpriced.reason
    assert "不以顶层 amount 代替" in unpriced.note
    assert any("缺经济快照订单 1 单" in n for n in res.notes)


def test_cancelled_zero_order_matches_zero_receivable_but_nonzero_shows_excess():
    orders = [_order("CX", gross=0, fee=0, cogs=0, status="已取消")]
    ok = reconcile_settlement(orders, {"CX": [_ar(1, "CX", "0.00", paid="0.00", bal="0.00")]})
    assert ok.amount_matched == 1 and ok.differences == ()
    assert ok.matched_rows[0].order_status == "已取消"

    bad = reconcile_settlement(orders, {"CX": [_ar(1, "CX", "20.00", paid="0.00", bal="20.00")]})
    assert bad.amount_matched == 0 and len(bad.differences) == 1
    row = bad.differences[0]
    assert row.diff == Decimal("-20.00") and row.diff_direction == "应收多记"
    assert row.order_status == "已取消"


def test_period_unknown_and_receivable_parsing_nulls_preserved():
    order = _order("NT", order_time="")
    res = reconcile_settlement([order], {"NT": [_ar(1, "NT", "100.00", paid=None, bal=None, ev="mismatch")]})
    assert res.matched_rows[0].period == "unknown"
    assert res.matched_rows[0].match_key == "NT|sale|USD|unknown"

    rec = receivable_from_erp(_ar(7, "N", None, paid=None, bal=None, ev=None, reversed_amount=None, vouchers=[]))
    assert rec.due_amount is None and rec.recorded_paid is None and rec.balance is None
    assert rec.reversed_amount is None and rec.evidence_status is None and rec.voucher_ids == ()
    assert rec.record_id == "7"


def test_evidence_status_counts_and_matched_verified():
    orders = [_order("A"), _order("B")]
    recs = {
        "A": [_ar(1, "A", "100.00", ev="verified", paid="100.00", bal="0.00")],
        "B": [_ar(2, "B", "100.00", ev="mismatch", paid=None, bal=None)],
    }
    res = reconcile_settlement(orders, recs)
    assert res.amount_matched == 2 and res.amount_matched_evidence_verified == 1
    assert res.evidence_status_counts == {"verified": 1, "mismatch": 1}
    assert all(isinstance(r, object) for r in res.matched_rows)


def test_evaluate_order_economics_and_recon_share_missing_econ_semantics():
    """规则层对「缺 economics」的判断与利润桥一致：不按 0 成本 / 0 预期。"""
    order = _order("M", with_econ=False)
    assert evaluate_order_economics(order).status == "MISSING_ECONOMICS"
    res = reconcile_settlement([order], {})
    assert res.unpriced_orders == 1 and res.compared_orders == 0
