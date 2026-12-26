"""商业发票逐单匹配规则测试（FR-048 辅助佐证；不认账、不改变结算）。"""
from decimal import Decimal

from src.rules.invoice_matching import invoice_status_counts, match_order_invoices


def _order(sn="SO-1", *, oid=11, currency="USD", gross_cents=10000, with_econ=True):
    order = {"id": oid, "order_sn": sn, "currency": currency}
    if with_econ:
        order["economics"] = {"gross_cents": gross_cents, "refund_cents": 0}
    return order


def _inv(inv_id=1, inv_no="CI-1", status="confirmed", currency="USD", amount="100.00"):
    return {
        "id": inv_id, "invoice_no": inv_no, "status": status,
        "currency": currency, "amount": amount, "source_resource": "sales-orders",
    }


def test_matched_requires_confirmed_amount_and_currency():
    rows = match_order_invoices(
        [_order()], {"11": [_inv(status="confirmed", amount="100.00")]},
    )
    row = rows[0]
    assert row.check_status == "matched" and row.category == "confirmed"
    assert row.valid_invoice_no == "CI-1" and row.diff == Decimal("0.00")
    assert "不替代应收/收款核对" in row.note


def test_draft_and_void_are_not_valid_evidence():
    rows = match_order_invoices(
        [_order("A", oid=1), _order("B", oid=2), _order("C", oid=3)],
        {"1": [_inv(status="draft")], "2": [_inv(status="void")],
         "3": [_inv(1, "CI-D", "draft"), _inv(2, "CI-V", "void")]},
    )
    by_sn = {r.order_sn: r for r in rows}
    assert by_sn["A"].check_status == "draft_only" and by_sn["A"].category == "pending"
    assert by_sn["B"].check_status == "voided_only"
    assert by_sn["C"].check_status == "draft_only" and "草稿/作废" in by_sn["C"].note
    assert all(r.valid_invoice_no is None for r in rows)


def test_amount_difference_and_currency_mismatch_are_hypotheses():
    rows = match_order_invoices(
        [_order("A", oid=1), _order("B", oid=2, currency="USD"), _order("C", oid=3, gross_cents=10000)],
        {"1": [_inv(amount="95.00")], "2": [_inv(currency="EUR")],
         "3": [_inv(status="confirmed", amount="100.00"), _inv(9, "CI-D", "draft")]},
    )
    by_sn = {r.order_sn: r for r in rows}
    a = by_sn["A"]
    assert a.check_status == "amount_difference" and a.category == "hypothesis"
    assert a.diff == Decimal("5.00") and "不认定少开票" in a.note
    b = by_sn["B"]
    assert b.check_status == "currency_mismatch" and b.diff is None
    c = by_sn["C"]
    assert c.check_status == "matched" and "草稿 1 张" in c.note


def test_multiple_confirmed_and_missing_invoice_are_flagged():
    rows = match_order_invoices(
        [_order("A", oid=1), _order("B", oid=2)],
        {"1": [_inv(1, "CI-1"), _inv(2, "CI-2")]},
    )
    by_sn = {r.order_sn: r for r in rows}
    assert by_sn["A"].check_status == "multiple_confirmed" and by_sn["A"].valid_invoice_no is None
    assert by_sn["B"].check_status == "missing" and "不据此认定违规" in by_sn["B"].note


def test_missing_economics_and_query_failure_are_pending_not_missing():
    rows = match_order_invoices(
        [_order("A", oid=1, with_econ=False), _order("B", oid=2), _order("C", oid=3, with_econ=False)],
        {"1": [_inv()]},
        invoice_errors={"2": "timeout", "3": "timeout"},
    )
    by_sn = {r.order_sn: r for r in rows}
    assert by_sn["A"].check_status == "unpriced_order" and by_sn["A"].valid_invoice_no == "CI-1"
    assert by_sn["B"].check_status == "pending_evidence" and "不代表未登记" in by_sn["B"].note
    assert by_sn["C"].check_status == "pending_evidence"
    assert invoice_status_counts(rows) == {"unpriced_order": 1, "pending_evidence": 2}


def test_missing_invoice_amount_is_not_zero():
    rows = match_order_invoices([_order()], {"11": [_inv(amount=None)]})
    row = rows[0]
    assert row.check_status == "amount_difference" and row.valid_invoice_amount is None
    assert row.diff is None and "金额缺失" in row.note
