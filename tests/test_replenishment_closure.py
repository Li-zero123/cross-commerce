"""智能供应链闭环回归（FR-027/028/029/032/034/035/036/037/025）。

覆盖：
- resume 幂等（二次调用不追加账本/步骤/PO 号）与审批单走到 EXECUTED；
- 执行后同幂等键重跑不回退状态、不产生副作用；
- 审批动作入账（含多人会签逐人记录、同一人重复批准不重复记账）与审批角色鉴权；
- 采购单状态流转（pending_approval → confirmed / rejected / failed）与 PO 号唯一分配；
- 写回权威校验失败（供应商不在主数据）与写回异常 → FAILED 短路（不继续到货步骤）；
- 到货跟踪刷新：检查日期达到 ETA 则 arrived；ERP 只读实绩确认；查无记录不编造已到。
"""
from datetime import date
from decimal import Decimal

import pytest

from src.agents.replenishment import ReplenishmentAgent
from src.agents.replenishment_inputs import build_demo_inputs
from src.config import GOLDEN_DIR
from src.control.approvals import ApprovalMachine, ApprovalState
from src.control.ledger import ActionLedger
from src.control.policy import PolicyVersion
from src.control.rbac import Role, allowed_operations, can
from src.domain.errors import DomainError, PermissionDeniedError
from src.repositories.memory import MemoryDraftRepository
from src.rules.purchase_orders import validate_purchase_order


def _agent(**kwargs):
    return ReplenishmentAgent(
        ledger=ActionLedger(),
        approvals=ApprovalMachine(),
        drafts=MemoryDraftRepository(),
        **kwargs,
    )


def _approved_agent(key: str):
    agent = _agent()
    run = agent.run(build_demo_inputs(), idempotency_key=key)
    approved = agent.approve(run.run_id, approver="采购经理")
    assert approved.status == "APPROVED"
    return agent, run.run_id


# ---------------------------------------------------------------- 幂等与执行
def test_resume_is_idempotent_and_approval_state_reaches_executed():
    agent, run_id = _approved_agent("K-RESUME-IDEM")
    before = len(agent.ledger)
    first = agent.resume(run_id, role="planner")
    assert first.status == "EXECUTED_LOCAL"
    assert first.approval.state == ApprovalState.EXECUTED
    assert first.approval.execution_ref == first.purchase_order.po_no == "PO-2026-0001"
    assert len(agent.ledger) == before + 1

    second = agent.resume(run_id, role="planner")
    assert second.status == "EXECUTED_LOCAL"
    assert second.approval.state == ApprovalState.EXECUTED
    assert second.purchase_order.po_no == first.purchase_order.po_no
    assert second.steps == first.steps
    assert len(agent.ledger) == before + 1  # 不追加账本、不重复分配 PO 号
    assert second.ledger_records[-1]["result"] == "executed_local"


def test_rerun_same_key_after_execution_does_not_regress_state_or_add_ledger():
    agent, run_id = _approved_agent("K-NO-REGRESS")
    done = agent.resume(run_id, role="planner")
    ledger_len = len(agent.ledger)
    again = agent.run(build_demo_inputs(), idempotency_key="K-NO-REGRESS")
    assert again.status == "EXECUTED_LOCAL"  # 不回退为 APPROVED / PENDING_APPROVAL
    assert again.approval.state == ApprovalState.EXECUTED
    assert again.purchase_order.po_no == done.purchase_order.po_no
    assert again.steps == done.steps
    assert len(agent.ledger) == ledger_len
    assert len(agent.drafts.list("purchase_order")) == 1


def test_second_distinct_run_gets_next_po_number():
    agent = _agent()
    r1 = agent.run(build_demo_inputs(), idempotency_key="K-PO-1")
    agent.approve(r1.run_id, approver="采购经理")
    d1 = agent.resume(r1.run_id, role="planner")
    r2 = agent.run(build_demo_inputs(), idempotency_key="K-PO-2")
    agent.approve(r2.run_id, approver="采购经理")
    d2 = agent.resume(r2.run_id, role="planner")
    assert d1.purchase_order.po_no == "PO-2026-0001"
    assert d2.purchase_order.po_no == "PO-2026-0002"
    assert d2.approval.execution_ref == "PO-2026-0002"


# ---------------------------------------------------------------- 审批入账与鉴权
def test_approval_action_is_recorded_and_role_separated():
    agent = _agent()
    run = agent.run(build_demo_inputs(), idempotency_key="K-APPROVE-LEDGER")
    with pytest.raises(PermissionDeniedError):
        agent.approve(run.run_id, approver="采购经理", role="planner")
    with pytest.raises(PermissionDeniedError):
        agent.approve(run.run_id, approver="采购经理", role="buyer")
    with pytest.raises(PermissionDeniedError):
        agent.approve(run.run_id, approver="采购经理", role="viewer")

    count_before = len(agent.ledger)
    approved = agent.approve(run.run_id, approver="采购经理")  # 默认 approver 角色
    assert approved.status == "APPROVED"
    records = agent.ledger.all_records()
    assert len(records) == count_before + 1
    record = records[-1]
    assert record.result == "approved" and record.actor == "采购经理"
    assert record.approval_ref == run.approval.request_id
    assert record.detail["approval_state"] == "APPROVED"
    assert record.detail["role"] == "approver"

    run2 = agent.run(build_demo_inputs(), idempotency_key="K-REJECT-ROLE")
    with pytest.raises(PermissionDeniedError):
        agent.reject(run2.run_id, actor="采购经理", reason="x", role="buyer")
    rejected = agent.reject(run2.run_id, actor="采购经理", reason="预算需复核")
    assert rejected.status == "REJECTED"
    assert rejected.purchase_order.status == "rejected"
    assert rejected.ledger_records[-1]["result"] == "rejected"


def test_multi_approval_records_each_approver_once():
    from dataclasses import replace

    agent = _agent()
    inp = replace(build_demo_inputs(budget_limit="1000000"), unit_cost=Decimal("10000"))
    run = agent.run(inp, autonomy="autonomous", idempotency_key="K-MULTI-LEDGER")
    agent.approve(run.run_id, approver="采购经理")
    n1 = len(agent.ledger)
    agent.approve(run.run_id, approver="采购经理")  # 同一人重复批准 → 不重复记账
    assert len(agent.ledger) == n1
    agent.approve(run.run_id, approver="财务")
    approved = agent.approve(run.run_id, approver="负责人")
    assert approved.status == "APPROVED"
    approved_records = [r for r in agent.ledger.all_records() if r.result == "approved"]
    assert [r.actor for r in approved_records] == ["采购经理", "财务", "负责人"]
    assert approved_records[-1].detail["approval_state"] == "APPROVED"


def test_rbac_approver_role_permissions():
    assert allowed_operations(Role.APPROVER) == frozenset({"read", "approve", "reject"})
    assert can("approver", "approve") and can("approver", "reject")
    assert not can("approver", "run") and not can("approver", "resume")
    for role in ("planner", "buyer", "viewer"):
        assert not can(role, "approve") and not can(role, "reject")


# ---------------------------------------------------------------- FR-028 权威校验 / FAILED 短路
def test_authority_validation_rules_unit():
    assert validate_purchase_order(supplier_code="SUP-B", quantity=72, supplier_master=["SUP-B"]).ok
    bad_qty = validate_purchase_order(supplier_code="SUP-B", quantity=0, supplier_master=["SUP-B"])
    assert not bad_qty.ok and bad_qty.code == "invalid_quantity"
    assert not validate_purchase_order(supplier_code="SUP-B", quantity=1.5, supplier_master=["SUP-B"]).ok
    not_in_master = validate_purchase_order(supplier_code="SUP-X", quantity=10, supplier_master=["SUP-B"])
    assert not not_in_master.ok and not_in_master.code == "supplier_not_in_master"
    missing_master = validate_purchase_order(supplier_code="SUP-B", quantity=10, supplier_master=None)
    assert not missing_master.ok and missing_master.code == "supplier_master_missing"


def test_write_authority_failure_short_circuits_to_failed_without_po_no():
    from dataclasses import replace

    agent = _agent()
    inp = replace(build_demo_inputs(), supplier_master_codes=("SUP-A",))  # 推荐 SUP-B 不在主数据
    run = agent.run(inp, idempotency_key="K-BAD-SUPPLIER")
    agent.approve(run.run_id, approver="采购经理")
    before = len(agent.ledger)
    failed = agent.resume(run.run_id, role="planner")
    assert failed.status == "FAILED" and failed.stop_code == "write_rejected"
    assert failed.purchase_order.status == "failed"
    assert failed.purchase_order.po_no is None
    assert failed.purchase_order.write_receipt["status"] == "rejected"
    assert failed.purchase_order.write_receipt["erp_written"] is False
    assert failed.approval.state == ApprovalState.APPROVED  # 未执行审批
    assert "supplier_not_in_master" == failed.evidence["write_authority_check"]["code"]
    assert failed.steps[-1].name == "write_erp" and failed.steps[-1].status == "FAILED"
    assert not any(s.name == "track_arrival" for s in failed.steps)  # 失败短路：不继续到货步骤
    assert len(agent.ledger) == before + 1
    assert failed.ledger_records[-1]["result"] == "failed"
    # 再次 resume 仍幂等返回 FAILED，不再追加记录
    again = agent.resume(run.run_id, role="planner")
    assert again.status == "FAILED" and len(agent.ledger) == before + 1


def test_writer_exception_short_circuits_to_failed():
    class _BoomWriter:
        mode = "boom"

        def write(self, order, *, po_no):
            raise RuntimeError("network down")

    agent = _agent(purchase_writer=_BoomWriter())
    run = agent.run(build_demo_inputs(), idempotency_key="K-WRITE-ERR")
    agent.approve(run.run_id, approver="采购经理")
    failed = agent.resume(run.run_id, role="planner")
    assert failed.status == "FAILED" and failed.stop_code == "write_error"
    assert failed.purchase_order.status == "failed"
    assert failed.purchase_order.po_no is None
    assert "network down" in failed.purchase_order.write_receipt["message"]
    assert failed.approval.state == ApprovalState.APPROVED
    assert failed.steps[-1].name == "write_erp" and failed.steps[-1].status == "FAILED"
    assert failed.ledger_records[-1]["result"] == "failed"


def test_pipeline_exception_short_circuits_to_failed(monkeypatch):
    import src.agents.replenishment as rep_module

    def _boom(*_a, **_k):
        raise RuntimeError("calc exploded")

    monkeypatch.setattr(rep_module, "forecast_sales", _boom)
    agent = _agent()
    run = agent.run(build_demo_inputs(), idempotency_key="K-PIPE-ERR")
    assert run.status == "FAILED" and run.stop_code == "pipeline_error"
    assert "calc exploded" in run.stop_message
    assert run.steps[-1].name == "pipeline" and run.steps[-1].status == "FAILED"
    assert run.draft_receipt is None and run.purchase_order is None
    assert run.ledger_records[-1]["result"] == "failed"


# ---------------------------------------------------------------- FR-037 到货确认
class _FakeReadERP:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def iter_items(self, key, params=None, *, max_pages=1):
        self.calls.append((key, dict(params or {})))
        if key != "purchase_orders":
            return iter(())
        wanted = (params or {}).get("custom_order_sn")
        return iter([dict(r) for r in self.rows if r.get("custom_order_sn") == wanted])


def test_refresh_tracking_by_date_and_readonly_erp_confirmation():
    agent, run_id = _approved_agent("K-TRACK")
    pending = agent.checkpoints.get(run_id).run
    with pytest.raises(DomainError):
        agent.refresh_tracking(run_id)  # 尚未写入 PO，不能跟踪
    done = agent.resume(run_id, role="planner")
    assert pending.purchase_order.po_no is None
    assert done.tracking["po_no"] == "PO-2026-0001" and done.tracking["state"] == "scheduled"

    # 查无 ERP 记录：保持 scheduled 并如实标注，不编造已到
    empty_erp = _FakeReadERP([])
    checked = agent.refresh_tracking(run_id, check_date=date(2026, 4, 1), erp=empty_erp)
    assert empty_erp.calls == [("purchase_orders", {"custom_order_sn": "PO-2026-0001"})]
    assert checked.tracking["state"] == "scheduled"
    assert "未检索到" in checked.tracking["note"]
    assert checked.ledger_records[-1]["result"] == "arrival_checked"

    # 检查日期达到/超过 ETA（2026-04-05）→ arrived
    by_date = agent.refresh_tracking(run_id, check_date=date(2026, 4, 5))
    assert by_date.tracking["state"] == "arrived"

    # ERP 实绩确认到货（received_qty ≥ 采购数量）→ arrived，优先于日期
    row = {
        "order_sn": "PO-ERP-0001", "custom_order_sn": "PO-2026-0001",
        "received_qty": 72, "status_text": "已完成",
    }
    erp = _FakeReadERP([row])
    confirmed = agent.refresh_tracking(run_id, check_date=date(2026, 4, 1), erp=erp)
    assert confirmed.tracking["state"] == "arrived"
    assert confirmed.tracking["confirmed_by"] == "erp:purchase_orders.order_sn=PO-ERP-0001"
    assert confirmed.ledger_records[-1]["detail"]["confirmed_by"].startswith("erp:purchase_orders")
    assert agent.checkpoints.get(run_id).run.tracking["state"] == "arrived"  # 已持久化到检查点
