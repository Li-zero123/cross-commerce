"""智能供应链 Agent（自动补货）编排测试（FR-019 ~ FR-041，对齐 docs/02_replenishment_decision_parameters.md）。"""
from datetime import date
from decimal import Decimal

import pytest

from src.agents.replenishment import ReplenishmentAgent, explain_run
from src.agents.replenishment_inputs import (
    DEMO_AS_OF,
    DEMO_SKU,
    InventoryFacts,
    ReplenishmentInputs,
    build_demo_inputs,
    build_erp_inputs,
    build_golden_inputs,
)
from src.control.approvals import ApprovalMachine, ApprovalState
from src.control.ledger import ActionLedger
from src.config import GOLDEN_DIR
from src.control.policy import PolicyRegistry, PolicyVersion
from src.domain.errors import DomainError, InvalidTransitionError, PermissionDeniedError
from src.repositories.memory import GoldenJsonStore, MemoryDraftRepository
from src.rules.replenishment import InTransitShipment, SalesWindow
from src.rules.suppliers import SupplierOffer


def _agent(**kwargs):
    return ReplenishmentAgent(
        ledger=ActionLedger(),
        approvals=ApprovalMachine(),
        drafts=MemoryDraftRepository(),
        **kwargs,
    )


def test_demo_inputs_match_parameter_doc_section3_exactly():
    agent = _agent()
    run = agent.run(build_demo_inputs(), idempotency_key="K-DEMO-DOC")
    m = run.decision_metrics
    f = run.inventory_facts
    assert run.status == "PENDING_APPROVAL" and run.stop_code is None
    assert m["daily_avg"] == "4"
    assert m["target_arrival_date"] == "2026-04-20"
    assert m["target_qty"] == "136"
    assert m["effective_in_transit"] == 0
    assert m["net_gap"] == "51"
    assert m["suggested_qty"] == 72
    assert m["cargo_value"] == "2808.00"
    assert m["status"] == "ok"
    assert m["approval_route"] == "auto"
    assert m["policy_decision"] == "approval"  # 采购单不可撤销，控制面必然审批
    assert f == {"on_hand": "15", "fba": "70", "reserved": "90", "unavailable": "114"}
    assert run.supplier_selection.recommended.supplier_code == "SUP-B"
    assert run.tracking["eta"] == "2026-04-05" and run.tracking["state"] == "scheduled"
    assert run.approval.state == ApprovalState.PENDING
    assert run.approval.required_approvers == ("采购经理",)
    assert run.checkpoint_state == "PENDING_APPROVAL"
    # FR-041：解释只拼装既有数字，不改变结论
    assert "2808.00" in run.explanation and "净缺口 51" in run.explanation
    assert "本地打桩" in run.explanation and "非真实 ERP 写入" in run.explanation
    # FR-027：采购单对象创建即带状态与审批引用；写回前无 PO 号
    assert run.purchase_order is not None
    assert run.purchase_order.status == "pending_approval"
    assert run.purchase_order.po_no is None
    assert run.purchase_order.approval_ref == run.approval.request_id
    assert run.purchase_order.quantity == 72
    assert str(run.purchase_order.cargo_value) == "2808.00"


def test_stop_conditions_short_circuit_and_record_ledger():
    agent = _agent()
    # 预算冲突（货值 2808 > 100）
    run = agent.run(build_demo_inputs(budget_limit="100"), idempotency_key="K-BUDGET")
    assert run.stopped and run.stop_code == "budget_conflict"
    assert run.decision_metrics["suggested_qty"] == 72  # 不擅自减量
    assert run.draft_receipt is None and run.approval is None
    assert run.checkpoint_state == "STOPPED"
    assert run.ledger_records[-1]["result"] == "stopped"
    assert run.ledger_records[-1]["policy_version"] == "v1"
    assert run.ledger_records[-1]["detail"]["stop_code"] == "budget_conflict"

    # 无合规供应商
    r2 = agent.run(
        build_demo_inputs(offers=(SupplierOffer("S", "S", "pending", "10", 5, 50),)),
        idempotency_key="K-SUP",
    )
    assert r2.stopped and r2.stop_code == "no_compliant_supplier"
    assert r2.draft_receipt is None


def test_idempotent_rerun_reuses_draft_and_approval():
    agent = _agent()
    inp = build_demo_inputs()
    r1 = agent.run(inp, idempotency_key="K-IDEM")
    r2 = agent.run(inp, idempotency_key="K-IDEM")
    assert r2.status == "PENDING_APPROVAL"
    assert r2.draft_receipt.receipt_id == r1.draft_receipt.receipt_id
    assert r2.approval.request_id == r1.approval.request_id
    assert r2.ledger_records == r1.ledger_records  # ACC-025：不追加账本记录
    assert r2.steps == r1.steps
    assert len(agent.ledger) == 1
    assert len(agent.drafts.list("purchase_order")) == 1


def test_approval_state_machine_resume_and_reject():
    agent = _agent()
    run = agent.run(build_demo_inputs(), idempotency_key="K-AP")
    with pytest.raises(DomainError):
        agent.resume(run.run_id, role="planner")
    with pytest.raises(PermissionDeniedError):
        agent.approve(run.run_id, approver="无权人员")
    assert agent.approve(run.run_id, approver="采购经理").status == "APPROVED"
    with pytest.raises(InvalidTransitionError):
        agent.approve(run.run_id, approver="采购经理")  # 已 APPROVED 不得重复审批
    with pytest.raises(PermissionDeniedError):
        agent.resume(run.run_id, role="buyer")
    done = agent.resume(run.run_id, role="planner")
    assert done.status == "EXECUTED_LOCAL"
    assert done.approval.state == ApprovalState.EXECUTED
    assert done.approval.execution_ref == "PO-2026-0001"
    assert done.purchase_order.po_no == "PO-2026-0001"
    assert done.purchase_order.status == "confirmed"
    assert done.purchase_order.write_mode == "local_stub"
    assert done.ledger_records[-1]["result"] == "executed_local"
    assert done.ledger_records[-1]["detail"]["write_mode"] == "local_stub"
    assert done.ledger_records[-1]["detail"]["erp_written"] is False
    assert done.ledger_records[-1]["detail"]["execution_ref"] == "PO-2026-0001"
    assert done.ledger_records[-1]["detail"]["approval_state"] == "EXECUTED"

    run2 = agent.run(build_demo_inputs(), idempotency_key="K-REJ")
    rejected = agent.reject(run2.run_id, actor="采购经理", reason="预算需复核")
    assert rejected.status == "REJECTED" and rejected.approval.state == ApprovalState.REJECTED
    assert rejected.purchase_order.status == "rejected"
    assert rejected.ledger_records[-1]["result"] == "rejected"


def test_multi_approval_requires_all_approvers():
    from dataclasses import replace

    agent = _agent()
    inp = replace(build_demo_inputs(budget_limit="1000000"), unit_cost=Decimal("10000"))  # 72 × 10000 = 720000 > 50 万
    run = agent.run(inp, autonomy="autonomous", idempotency_key="K-MULTI")
    assert run.decision_metrics["approval_route"] == "multi_approval"
    assert run.decision_metrics["policy_decision"] == "multi_approval"
    assert run.approval.required_approvers == ("采购经理", "财务", "负责人")
    assert agent.approve(run.run_id, approver="采购经理").status == "PENDING_APPROVAL"
    assert agent.approve(run.run_id, approver="采购经理").status == "PENDING_APPROVAL"  # 同一人幂等
    assert agent.approve(run.run_id, approver="财务").status == "PENDING_APPROVAL"
    assert agent.approve(run.run_id, approver="负责人").status == "APPROVED"


def test_write_side_flag_true_still_uses_local_stub_and_never_claims_erp_write():
    agent = _agent(write_side_enabled=True)
    run = agent.run(build_demo_inputs(), idempotency_key="K-WRITE")
    agent.approve(run.run_id, approver="采购经理")
    done = agent.resume(run.run_id, role="planner")
    assert done.status == "EXECUTED_LOCAL"
    assert done.purchase_order.write_receipt["erp_written"] is False
    assert done.purchase_order.write_receipt["mode"] == "local_stub"
    assert done.ledger_records[-1]["detail"]["erp_written"] is False


def test_rbac_and_policy_version_recalculation():
    agent = _agent()
    with pytest.raises(PermissionDeniedError):
        agent.run(build_demo_inputs(), role="viewer")
    registry = PolicyRegistry()
    strict = PolicyVersion(version="v2-strict", auto_below=Decimal("2000"))
    registry.register(strict, activate=True)
    agent2 = _agent(policy_registry=registry)
    run = agent2.run(build_demo_inputs(), idempotency_key="K-V2", policy_version="v2-strict")
    assert run.decision_metrics["cargo_value"] == "2808.00"
    assert run.decision_metrics["policy_version"] == "v2-strict"
    assert run.decision_metrics["approval_route"] == "approval"
    assert agent2.ledger.all_records()[0].policy_version == "v2-strict"


def test_inventory_facts_available_fallback_and_no_zero_invention():
    facts = InventoryFacts.from_records([
        {"warehouse_name": "本地仓", "quantity": 100, "available": 80, "defective": 3, "unavailable_other": 2},
        {"warehouse_name": "美国FBA平台仓", "quantity": 50, "available": 40},
    ])
    assert facts.on_hand == Decimal("80")
    assert facts.fba == Decimal("40")
    assert facts.reserved == Decimal("30")  # (100-80) + (50-40)
    assert facts.unavailable == Decimal("5")

    fallback = InventoryFacts.from_records([
        {"warehouse_name": "本地仓", "quantity": 12},  # available 缺失 → 回退 quantity
    ])
    assert fallback.on_hand == Decimal("12") and fallback.fba is None
    assert InventoryFacts.from_records([]).on_hand is None


def test_golden_inputs_offline_and_capture_snapshot_fields():
    store = GoldenJsonStore(GOLDEN_DIR)
    inp = build_golden_inputs(store, sku="DRS-RD-S", as_of=date(2026, 12, 1), safety_days=14)
    assert inp.source == "golden"
    assert inp.sales_windows == () or all(w.days in (7, 30) for w in inp.sales_windows)
    run = _agent().run(inp, idempotency_key="K-GOLDEN")
    assert run.status in ("STOPPED", "PENDING_APPROVAL")
    assert "DRS-RD-S" in explain_run(run)


class _FakeERP:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def iter_items(self, key, params=None, *, page_size=None, max_pages=None):
        params = dict(params or {})
        self.calls.append((key, params))
        for row in self.data.get(key, []):
            if "sku" in params and row.get("sku") != params["sku"]:
                continue
            if "date_from" in params and str(row.get("order_time", ""))[:10] < params["date_from"]:
                continue
            if "date_to" in params and str(row.get("order_time", ""))[:10] > params["date_to"]:
                continue
            yield dict(row)


def test_build_erp_inputs_pushdown_filters_and_conservative_in_transit():
    fake = _FakeERP({
        "products": [{"sku": "SKU-X", "cost": "10", "moq": 10, "procurement_lead_days": 5, "default_carton_qty": 10}],
        "replenishment": [{"sku": "SKU-X", "safety_days": 7}],
        "sales_orders": [
            {"sku": "SKU-X", "order_time": "2026-11-20 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": "SKU-X", "quantity": 30}]},
            {"sku": "SKU-X", "order_time": "2026-11-21 10:00:00", "status_text": "已取消",
             "item_list": [{"sku": "SKU-X", "quantity": 99}]},
        ],
        "inventory": [
            {"sku": "SKU-X", "warehouse_name": "本地仓", "quantity": 20, "available": 15},
            {"sku": "SKU-X", "warehouse_name": "美国FBA平台仓", "quantity": 10, "available": 8},
        ],
        "supplier_quotes": [
            {"supplier_code": "SUP-1", "sku": "SKU-X", "unit_price": "9.50", "lead_days": 4,
             "minimum_quantity": 10, "enabled": True, "version": 2, "status": "active",
             "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        ],
        "suppliers": [{"supplier_code": "SUP-1", "name": "A", "status_text": "启用"}],
        "shipments": [{"shipment_id": "SHP-1", "shipment_name": "补货 SKU-X", "expected_arrival_date": "2026-12-01"}],
    })
    inp = build_erp_inputs(fake, sku="SKU-X", as_of=date(2026, 11, 30), budget_limit="10000")
    calls = dict(fake.calls)
    assert "date_from" in calls["sales_orders"] and "date_to" in calls["sales_orders"]
    assert calls["products"]["sku"] == "SKU-X"
    assert inp.sales_windows[-1].net_units == 30  # 取消订单已剔除
    assert inp.inventory.on_hand == Decimal("15") and inp.inventory.fba == Decimal("8")
    assert inp.shipments == ()  # 货件无数量字段，保守不抵扣
    assert "保守不抵扣" in inp.evidence["shipments_policy"]
    assert len(inp.offers) == 1 and inp.offers[0].compliance == "ok"
    run = _agent().run(inp, idempotency_key="K-ERP")
    assert run.status == "PENDING_APPROVAL"
    assert run.decision_metrics["daily_avg"] == "1"
    assert run.decision_metrics["effective_in_transit"] == 0


def test_forecast_attached_and_optional_target_baseline_override():
    from dataclasses import replace
    from src.rules.replenishment import SalesWindow

    agent = _agent()
    # 默认：目标库存仍按最长窗口（演示金样 7d/30d 均为 4/天，结果不变）
    run = agent.run(build_demo_inputs(), idempotency_key="K-FC-DEFAULT")
    assert run.forecast is not None and run.forecast.ok
    assert run.forecast.baseline_daily == Decimal("4.0000")
    assert run.decision_metrics["daily_avg"] == "4"
    assert run.decision_metrics["daily_avg_source"] == "longest_window"
    assert "销量预测基线 4.0000" in run.explanation and "仍按规格最长窗口日均计算" in run.explanation

    # 开启预测基线：7d 升温（70 件）而 30d 为 120 件 → 基线 (10+4)/2=7，与最长窗口 4 不同
    hot = replace(
        build_demo_inputs(use_forecast=True),
        sales_windows=(SalesWindow(7, 70), SalesWindow(30, 120)),
    )
    run2 = _agent().run(hot, idempotency_key="K-FC-ON")
    f = run2.forecast
    assert f.ok and f.trend == "up" and f.baseline_daily == Decimal("7.0000")
    assert run2.decision_metrics["daily_avg"] == "7.0000"
    assert run2.decision_metrics["daily_avg_source"] == "forecast_baseline"
    assert run2.decision_metrics["target_qty"] == "238.0000"  # 7 × (20+14)
    assert run2.decision_metrics["suggested_qty"] == 168  # 净缺口 238−15−70=153 → ceil(153/24)×24
    assert "按预测基线计算" in run2.explanation

    # 预测未知时不回退臆造：仍按最长窗口口径，且不报错
    missing_long = replace(build_demo_inputs(use_forecast=True), sales_windows=(SalesWindow(7, 28), SalesWindow(30, None)))
    run3 = _agent().run(missing_long, idempotency_key="K-FC-MISS")
    assert run3.forecast.status == "unknown"
    assert run3.decision_metrics["daily_avg_source"] == "longest_window"
    assert run3.status == "STOPPED" and run3.stop_code == "missing_sales"


def test_assist_autonomy_denies_and_short_circuits_before_draft():
    agent = _agent()
    run = agent.run(build_demo_inputs(), autonomy="assist", idempotency_key="K-ASSIST")
    assert run.status == "STOPPED" and run.stop_code == "policy_deny"
    assert run.policy_result.decision.value == "deny"
    assert run.draft_receipt is None and run.approval is None
    assert run.ledger_records[-1]["result"] == "denied"
    assert "policy_deny" in run.explanation


def test_shared_empty_ledger_instance_is_not_replaced():
    ledger = ActionLedger()
    agent = ReplenishmentAgent(ledger=ledger, approvals=ApprovalMachine(), drafts=MemoryDraftRepository())
    assert agent.ledger is ledger  # 空账本 len==0 不能被 `or` 当假值替换
    agent.run(build_demo_inputs(), idempotency_key="K-SHARED")
    assert len(ledger) == 1


def test_build_erp_inputs_supplier_status_and_quote_window_by_as_of():
    """供应商在用状态（启用/合作中/正常）视为合规；报价有效期按 as_of 判定而非拉取日状态。"""
    base = {
        "products": [{"sku": "SKU-X", "cost": "10", "moq": 10, "procurement_lead_days": 5, "default_carton_qty": 10}],
        "replenishment": [{"sku": "SKU-X", "safety_days": 7, "created_at": "2026-02-01T00:00:00+00:00"}],
        "sales_orders": [
            {"sku": "SKU-X", "order_time": "2026-03-10 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": "SKU-X", "quantity": 30}]},
        ],
        "inventory": [
            {"sku": "SKU-X", "warehouse_name": "本地仓", "quantity": 20, "available": 15},
            {"sku": "SKU-X", "warehouse_name": "美国FBA平台仓", "quantity": 10, "available": 8},
        ],
        "shipments": [],
    }
    quotes = [
        # 拉取日看 status=expired，但 valid 窗口覆盖 as_of=2026-03-31 → 应按有效期视为有效
        {"supplier_code": "SUP-1", "sku": "SKU-X", "unit_price": "9.50", "lead_days": 4,
         "minimum_quantity": 10, "enabled": True, "version": 1, "status": "expired",
         "valid_from": "2026-03-01", "valid_to": "2026-04-30"},
        # 窗口已过期 → 必须剔除
        {"supplier_code": "SUP-3", "sku": "SKU-X", "unit_price": "8.00", "lead_days": 3,
         "minimum_quantity": 10, "enabled": True, "version": 1, "status": "expired",
         "valid_from": "2025-01-01", "valid_to": "2025-12-31"},
    ]
    suppliers = [
        {"supplier_code": "SUP-1", "name": "合作中供应商", "status_text": "合作中"},
        {"supplier_code": "SUP-2", "name": "正常供应商", "status_text": "正常"},
        {"supplier_code": "SUP-3", "name": "过期报价供应商", "status_text": "启用"},
        {"supplier_code": "SUP-4", "name": "停用供应商", "status_text": "停用"},
    ]
    data = {**base, "supplier_quotes": quotes, "suppliers": suppliers}
    inp = build_erp_inputs(_FakeERP(data), sku="SKU-X", as_of=date(2026, 3, 31), budget_limit="10000")
    assert [(o.supplier_code, o.compliance) for o in inp.offers] == [("SUP-1", "ok")]

    # 正常状态同样合规；停用不合规（pending → 硬过滤）
    data2 = {**base, "suppliers": suppliers, "supplier_quotes": [
        {"supplier_code": "SUP-2", "sku": "SKU-X", "unit_price": "9.00", "lead_days": 4,
         "minimum_quantity": 10, "enabled": True, "version": 1, "status": "effective",
         "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        {"supplier_code": "SUP-4", "sku": "SKU-X", "unit_price": "7.00", "lead_days": 4,
         "minimum_quantity": 10, "enabled": True, "version": 1, "status": "effective",
         "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
    ]}
    inp2 = build_erp_inputs(_FakeERP(data2), sku="SKU-X", as_of=date(2026, 3, 31), budget_limit="10000")
    assert [(o.supplier_code, o.compliance) for o in inp2.offers] == [("SUP-2", "ok"), ("SUP-4", "pending")]
