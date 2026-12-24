from decimal import Decimal

from src.rules.reconciliation import (
    SettlementLine,
    reconcile,
    signed_amount,
    sort_diffs,
    summarize_missing_details,
)


def _line(order="SO-1", ttype="sale", cur="USD", period="2026-11", amount="100", rid="R1", effect="income", fee_ver="FEE-2026.11", src="settlement"):
    return SettlementLine(order, ttype, cur, period, amount, rid, effect, fee_ver, src)


def test_multiple_settlements_are_aggregated_and_flagged_as_row_inflation():
    result = reconcile(
        [_line(amount="100")],
        [_line(amount="60", rid="A1"), _line(amount="40", rid="A2")],
    )
    assert result.total_keys == 1 and result.matched_count == 1
    assert result.diffs == ()
    assert result.row_inflated_keys == ("SO-1|sale|USD|2026-11",)


def test_confirmed_difference_with_fee_rate_version():
    result = reconcile([_line(amount="100")], [_line(amount="90", rid="A1")])
    diff = result.diffs[0]
    assert diff.classification == "confirmed_difference"
    assert diff.expected_amount == Decimal("100.00")
    assert diff.actual_amount == Decimal("90.00")
    assert diff.difference == Decimal("-10.00")
    assert diff.fee_rate_version == "FEE-2026.11"
    assert "待验证假设" in diff.hypothesis
    assert diff.actionability == 3


def test_missing_fee_rate_version_only_marks_difference():
    result = reconcile([_line(amount="100")], [_line(amount="90", rid="A1", fee_ver=None)])
    diff = result.diffs[0]
    assert diff.classification == "pending_fee_rate_version"
    assert "不认定平台收费错误" in diff.hypothesis
    assert diff.fee_rate_version is None
    assert result.missing_fee_rate_keys == ("SO-1|sale|USD|2026-11",)


def test_missing_sign_semantics_blocks_comparison():
    result = reconcile([_line(amount="100")], [_line(amount="90", rid="A1", effect=None)])
    diff = result.diffs[0]
    assert diff.classification == "pending_sign_semantics"
    assert diff.difference is None
    assert result.pending_sign_keys == ("SO-1|sale|USD|2026-11",)


def test_deduction_sign_semantics_are_applied():
    assert signed_amount(_line(amount="30", effect="deduction")) == Decimal("-30")
    matched = reconcile(
        [_line(ttype="refund", amount="30", effect="deduction")],
        [_line(ttype="refund", amount="30", rid="A1", effect="deduction")],
    )
    assert matched.matched_count == 1 and matched.diffs == ()
    wrong_sign = reconcile(
        [_line(ttype="refund", amount="30", effect="deduction")],
        [_line(ttype="refund", amount="30", rid="A1", effect="income")],
    )
    assert wrong_sign.diffs[0].difference == Decimal("60.00")


def test_missing_actual_and_missing_expected():
    only_expected = reconcile([_line(amount="100")], [])
    diff = only_expected.diffs[0]
    assert diff.classification == "missing_actual"
    assert diff.expected_amount == Decimal("100.00") and diff.actual_amount == Decimal("0.00")
    assert diff.difference == Decimal("-100.00")
    only_actual = reconcile([], [_line(amount="50", rid="A1")])
    diff2 = only_actual.diffs[0]
    assert diff2.classification == "missing_expected"
    assert diff2.expected_amount == Decimal("0.00") and diff2.actual_amount == Decimal("50.00")
    assert diff2.difference == Decimal("50.00")


def test_difference_sorting_by_amount_then_actionability():
    expected = [
        _line(order="BIG", amount="20000", rid="E-BIG"),
        _line(order="SMALL", amount="2", rid="E-SMALL"),
        _line(order="NOFEE", amount="2", rid="E-NOFEE"),
        _line(order="UNKNOWN", amount="5", rid="E-UNK"),
    ]
    actual = [
        _line(order="BIG", amount="10000", rid="A-BIG"),
        _line(order="SMALL", amount="1", rid="A-SMALL"),
        _line(order="NOFEE", amount="1", rid="A-NOFEE", fee_ver=None),
        _line(order="UNKNOWN", amount="5", rid="A-UNK", effect=None),
    ]
    result = reconcile(expected, actual)
    order = [d.order_sn for d in result.diffs]
    assert order == ["BIG", "SMALL", "NOFEE", "UNKNOWN"]
    assert result.diffs[0].difference == Decimal("-10000.00")
    assert result.diffs[-1].classification == "pending_sign_semantics"
    assert sort_diffs(result.diffs) == list(result.diffs)


def test_period_currency_and_transaction_type_split_match_keys():
    result = reconcile(
        [_line(order="SO-2", amount="100", period="2026-10", cur="USD")],
        [_line(order="SO-2", amount="100", rid="A1", period="2026-11", cur="USD")],
    )
    assert result.total_keys == 2
    assert {d.classification for d in result.diffs} == {"missing_expected", "missing_actual"}


def test_missing_detail_summary():
    records = [
        {"order_sn": "SO-1", "ad_fee": "1.00", "product_cost": "2.00"},
        {"order_sn": "SO-2", "ad_fee": None, "product_cost": "2.00"},
        {"order_sn": "SO-3", "ad_fee": "", "product_cost": None},
    ]
    summary = summarize_missing_details(records, ["ad_fee", "product_cost"])
    assert summary.missing_count == 2
    assert summary.missing_order_sns == ("SO-2", "SO-3")
    assert "待核对" in summary.note and "按 0" in summary.note
