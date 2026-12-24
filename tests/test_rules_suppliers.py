from decimal import Decimal

import pytest

from src.rules.suppliers import SupplierOffer, select_supplier


def _acc013_offers():
    return [
        SupplierOffer("SUP-A", "供应商A", "ok", "14.20", 10, 100),
        SupplierOffer("SUP-B", "供应商B", "ok", "15.60", 5, 50, quality_note="质量下降"),
        SupplierOffer("SUP-C", "供应商C", "pending", "12.00", 20, 100),
    ]


def test_acc013_recommends_sup_b_with_tradeoff_reason():
    selection = select_supplier(_acc013_offers())
    assert selection.status == "OK" and selection.stop_code is None
    winner = selection.recommended
    assert winner.supplier_code == "SUP-B"
    assert winner.composite_score == Decimal("88.41")
    assert winner.quality_score == Decimal("60.00")  # 有质量备注 → 100 降至 60
    assert winner.price_score == Decimal("91.03")
    assert selection.excluded_non_compliant == ("SUP-C",)
    assert [s.supplier_code for s in selection.ranked] == ["SUP-B", "SUP-A"]
    assert [s.rank for s in selection.ranked] == [1, 2]
    runner_up = selection.ranked[1]
    assert runner_up.composite_score == Decimal("80.00")
    text = " ".join(selection.reasons)
    assert "缺货风险" in text  # 价高但交期短 → 点明取舍
    assert "质量下降" in text
    assert "SUP-C" not in text  # 不合规供应商不进入推荐理由


def test_no_compliant_supplier_stops():
    selection = select_supplier([
        SupplierOffer("SUP-X", "X", "blocked", "10.00", 5, 50),
        SupplierOffer("SUP-Y", "Y", "pending", "11.00", 6, 60),
    ])
    assert selection.status == "STOPPED"
    assert selection.stop_code == "no_compliant_supplier"
    assert selection.recommended is None
    assert selection.ranked == ()
    assert selection.excluded_non_compliant == ("SUP-X", "SUP-Y")


def test_single_compliant_supplier_gets_100():
    selection = select_supplier([SupplierOffer("SUP-Z", "Z", "ok", "9.90", 7, 30)])
    winner = selection.recommended
    assert winner is not None
    assert winner.composite_score == Decimal("100.00")
    assert all(
        score == Decimal("100.00")
        for score in (winner.price_score, winner.lead_score, winner.quality_score, winner.moq_score)
    )
    assert "均为最优" in selection.reasons[0]


def test_cheaper_but_slower_loses_and_reason_cites_cheapest_lead():
    offers = [
        SupplierOffer("SUP-CHEAP", "便宜慢", "ok", "10.00", 20, 50),
        SupplierOffer("SUP-FAST", "贵快", "ok", "11.00", 5, 50),
    ]
    selection = select_supplier(offers)
    winner = selection.recommended
    assert winner.supplier_code == "SUP-FAST"
    assert winner.price_score == Decimal("90.91")
    assert winner.composite_score == Decimal("96.36")
    assert "最低价供应商 20 天" in selection.reasons[0]


def test_invalid_offer_raises():
    with pytest.raises(ValueError):
        select_supplier([SupplierOffer("SUP-BAD", "坏数据", "ok", "0", 5, 50)])
