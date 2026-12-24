from datetime import date
from decimal import Decimal

from src.control.policy import PolicyVersion
from src.rules.replenishment import (
    STOP_CODES,
    InTransitShipment,
    SalesWindow,
    compute_daily_sales,
    compute_replenishment,
    effective_in_transit,
)
from src.rules.suppliers import SupplierOffer, select_supplier


def _base_inputs(**overrides):
    inputs = dict(
        as_of=date(2026, 11, 29),
        sales_windows=[SalesWindow(7, 49), SalesWindow(30, 210)],
        on_hand=10,
        fba=5,
        shipments=[],
        lead_days=10,
        safety_days=25,
        moq=100,
        carton_qty=120,
        unit_cost="5.00",
    )
    inputs.update(overrides)
    return inputs


def test_daily_sales_uses_longest_window():
    assert compute_daily_sales([SalesWindow(7, 49), SalesWindow(30, 210)]) == Decimal("7")
    assert compute_daily_sales([SalesWindow(30, None)]) is None
    assert compute_daily_sales([]) is None


def test_acc011_net_gap_230_suggests_240():
    result = compute_replenishment(**_base_inputs())
    assert result.status == "OK" and result.stop_code is None
    assert result.daily_sales == Decimal("7")
    assert result.target_stock == Decimal("245")
    assert result.effective_in_transit == 0
    assert result.net_gap == Decimal("230")
    assert result.suggested_qty == 240  # ceil(max(230,100)/120)*120
    assert result.order_value == Decimal("1200.00")
    assert result.target_arrival_date == date(2026, 12, 9)
    assert result.approval_route == "auto"
    assert result.risk_level == "low"
    assert result.approvers == ()
    assert result.policy_version == "v1"


def test_moq_floor_and_carton_rounding():
    result = compute_replenishment(**_base_inputs(on_hand=240, fba=0))
    assert result.net_gap == Decimal("5")
    assert result.suggested_qty == 120  # max(5,100)=100 → 1 箱


def test_in_transit_dedupes_filters_and_cuts_suggestion():
    shipments = [
        InTransitShipment("SHP-1", 130, "confirmed", date(2026, 12, 9)),  # ≤ 目标到仓日
        InTransitShipment("SHP-1", 130, "confirmed", date(2026, 12, 9)),  # 重复货件号
        InTransitShipment("SHP-2", 60, "confirmed", date(2026, 12, 10)),   # 晚于目标到仓日
        InTransitShipment("SHP-3", 40, "pending", date(2026, 12, 1)),      # 未确认
        InTransitShipment("SHP-4", 20, "confirmed", None),                 # 无预计可售日
    ]
    assert effective_in_transit(shipments, date(2026, 12, 9)) == 130
    result = compute_replenishment(**_base_inputs(shipments=shipments))
    assert result.effective_in_transit == 130
    assert result.net_gap == Decimal("100")
    assert result.suggested_qty == 120


def test_eight_stop_conditions_cover_all_codes():
    # 1) 销量缺失
    r = compute_replenishment(**_base_inputs(sales_windows=[SalesWindow(30, None)]))
    assert r.stopped and r.stop_code == "missing_sales"
    # 2) 库存为负
    r = compute_replenishment(**_base_inputs(on_hand=-1))
    assert r.stopped and r.stop_code == "negative_inventory"
    # 3) 箱规为 0 / 缺失
    r = compute_replenishment(**_base_inputs(carton_qty=0))
    assert r.stopped and r.stop_code == "invalid_carton"
    r = compute_replenishment(**_base_inputs(carton_qty=None))
    assert r.stopped and r.stop_code == "invalid_carton"
    # 4) 货值超预算（不擅自减量）
    r = compute_replenishment(**_base_inputs(budget_limit="1000"))
    assert r.stopped and r.stop_code == "budget_conflict"
    assert r.suggested_qty == 240  # 不因预算缩减
    assert r.order_value == Decimal("1200.00")
    # 5) 同幂等键换数量
    r = compute_replenishment(**_base_inputs(idempotency_key="K-1", existing_draft_qty=120))
    assert r.stopped and r.stop_code == "idempotency_conflict"
    # 6) 无合规供应商
    selection = select_supplier([SupplierOffer("SUP-X", "X", "pending", "10.00", 5, 50)])
    assert selection.status == "STOPPED" and selection.stop_code == "no_compliant_supplier"
    # 7) 库存缺失（守卫：不臆造 0）
    r = compute_replenishment(**_base_inputs(fba=None))
    assert r.stopped and r.stop_code == "missing_inventory"
    # 8) 规则不完整（守卫）
    assert compute_replenishment(**_base_inputs(unit_cost=None)).stop_code == "invalid_rule"
    assert compute_replenishment(**_base_inputs(lead_days=None)).stop_code == "invalid_rule"
    assert compute_replenishment(**_base_inputs(moq=0)).stop_code == "invalid_rule"
    assert set(STOP_CODES) == {
        "missing_sales", "negative_inventory", "invalid_carton", "budget_conflict",
        "idempotency_conflict", "no_compliant_supplier", "missing_inventory", "invalid_rule",
    }


def test_same_idempotency_key_same_qty_passes():
    r = compute_replenishment(**_base_inputs(idempotency_key="K-1", existing_draft_qty=240))
    assert r.status == "OK" and r.suggested_qty == 240


def test_approval_route_by_order_value_and_policy_version():
    # 240 × 50 = 12,000 → approval / medium / 采购经理
    r = compute_replenishment(**_base_inputs(unit_cost="50.00"))
    assert r.order_value == Decimal("12000.00")
    assert r.approval_route == "approval" and r.risk_level == "medium"
    assert r.approvers == ("采购经理",)
    # 240 × 2500 = 600,000 → multi_approval / high
    r = compute_replenishment(**_base_inputs(unit_cost="2500.00"))
    assert r.order_value == Decimal("600000.00")
    assert r.approval_route == "multi_approval" and r.risk_level == "high"
    assert r.approvers == ("采购经理", "财务", "负责人")
    # 同一金额跨策略版本复算为不同风险档：240 × 30 = 7,200（v1 auto，v2-strict approval）
    r_v1 = compute_replenishment(**_base_inputs(unit_cost="30.00"))
    assert r_v1.order_value == Decimal("7200.00")
    assert r_v1.approval_route == "auto" and r_v1.policy_version == "v1"
    v2 = PolicyVersion(version="v2-strict", auto_below=Decimal("5000"), multi_above=Decimal("500000"))
    r_v2 = compute_replenishment(**_base_inputs(unit_cost="30.00", policy_version=v2))
    assert r_v2.order_value == Decimal("7200.00")
    assert r_v2.approval_route == "approval" and r_v2.risk_level == "medium"
    assert r_v2.policy_version == "v2-strict"
