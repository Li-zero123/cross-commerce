"""自动补货 Agent 编排测试（FR-019 ~ FR-041，对齐 docs/02_replenishment_decision_parameters.md）。"""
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
    assert "写侧未启用" in run.explanation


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
    assert r2.ledger_records[-1]["result"] == "idempotent_hit"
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
    assert done.ledger_records[-1]["result"] == "executed_local"
    assert done.ledger_records[-1]["detail"]["write_side_enabled"] is False
    assert done.ledger_records[-1]["detail"]["execution_ref"].startswith("LOCAL-DRAFT-ONLY-")

    run2 = agent.run(build_demo_inputs(), idempotency_key="K-REJ")
    rejected = agent.reject(run2.run_id, actor="采购经理", reason="预算需复核")
    assert rejected.status == "REJECTED" and rejected.approval.state == ApprovalState.REJECTED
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


def test_write_side_never_enabled_even_if_flag_true():
    agent = _agent(write_side_enabled=True)
    run = agent.run(build_demo_inputs(), idempotency_key="K-WRITE")
    agent.approve(run.run_id, approver="采购经理")
    with pytest.raises(DomainError, match="写侧已冻结"):
        agent.resume(run.run_id, role="planner")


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
