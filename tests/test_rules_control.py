from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.control.approvals import ApprovalMachine, ApprovalState
from src.control.ledger import ActionLedger
from src.control.policy import (
    ActionIntent,
    ActionKind,
    AutonomyLevel,
    PolicyDecision,
    PolicyRegistry,
    PolicyVersion,
    RiskLevel,
    RiskRoute,
    decide_policy,
)
from src.control.rbac import Operation, Role, allowed_operations, can, require_permission
from src.domain.errors import InvalidTransitionError, PermissionDeniedError


# ---------------------------------------------------------------- 风险分级 / 策略
def test_risk_tiers_boundaries():
    policy = PolicyVersion("v1")
    assert policy.classify("9999.99").route == RiskRoute.AUTO
    assert policy.classify("9999.99").risk_level == RiskLevel.LOW
    assert policy.classify("10000") == policy.classify("10000")
    mid = policy.classify("10000")
    assert mid.route == RiskRoute.APPROVAL and mid.risk_level == RiskLevel.MEDIUM
    assert mid.approvers == ("采购经理",)
    top = policy.classify("500000")
    assert top.route == RiskRoute.APPROVAL and top.risk_level == RiskLevel.MEDIUM
    over = policy.classify("500000.01")
    assert over.route == RiskRoute.MULTI_APPROVAL and over.risk_level == RiskLevel.HIGH
    assert over.approvers == ("采购经理", "财务", "负责人")
    with pytest.raises(ValueError):
        policy.classify("-1")


def test_payment_always_denied_read_always_auto():
    payment = ActionIntent("supplier_payment", ActionKind.PAYMENT, "1000")
    for autonomy in AutonomyLevel:
        result = decide_policy(payment, autonomy=autonomy)
        assert result.decision == PolicyDecision.DENY and result.approvers == ()
        assert "付款" in result.reason
    read = ActionIntent("read_report", ActionKind.READ, "999999")
    for autonomy in AutonomyLevel:
        result = decide_policy(read, autonomy=autonomy)
        assert result.decision == PolicyDecision.AUTO and result.approvers == ()


def test_autonomy_matrix():
    low = ActionIntent("ad_budget", ActionKind.WRITE, "500")
    medium = ActionIntent("ad_budget", ActionKind.WRITE, "10000")
    high = ActionIntent("ad_budget", ActionKind.WRITE, "600000")
    # 辅助：写操作全 deny
    for intent in (low, medium, high):
        assert decide_policy(intent, autonomy="assist").decision == PolicyDecision.DENY
    # 半自动：approval / approval / multi_approval
    assert decide_policy(low, autonomy="semi").decision == PolicyDecision.APPROVAL
    assert decide_policy(low, autonomy="semi").approvers == ("采购经理",)
    assert decide_policy(medium, autonomy="semi").decision == PolicyDecision.APPROVAL
    assert decide_policy(high, autonomy="semi").decision == PolicyDecision.MULTI_APPROVAL
    assert decide_policy(high, autonomy="semi").approvers == ("采购经理", "财务", "负责人")
    # 自治：auto / approval / multi_approval
    assert decide_policy(low, autonomy="autonomous").decision == PolicyDecision.AUTO
    assert decide_policy(medium, autonomy="autonomous").decision == PolicyDecision.APPROVAL
    assert decide_policy(high, autonomy="autonomous").decision == PolicyDecision.MULTI_APPROVAL


def test_purchase_order_always_requires_approval_even_in_autonomous_low_band():
    intent = ActionIntent("purchase_order", ActionKind.WRITE, "1200", target="SKU-A")
    result = decide_policy(intent, autonomy="autonomous")
    assert result.decision == PolicyDecision.APPROVAL  # 由 auto 升级为 approval
    assert result.risk_level == RiskLevel.LOW and result.approvers == ("采购经理",)
    assert "必然走审批" in result.reason
    # 其他不可撤销写操作同样升级
    irreversible = ActionIntent("bulk_refund", ActionKind.WRITE, "100", irreversible=True)
    assert decide_policy(irreversible, autonomy="autonomous").decision == PolicyDecision.APPROVAL


def test_policy_versions_register_rollback_and_cross_version_recalculation():
    registry = PolicyRegistry()
    registry.register(PolicyVersion("v2", auto_below=Decimal("5000"), multi_above=Decimal("100000")))
    assert registry.active_version == "v1"
    assert registry.classify("8000").route == RiskRoute.AUTO
    assert registry.classify("8000", "v2").route == RiskRoute.APPROVAL
    assert registry.classify("8000", "v2").risk_level == RiskLevel.MEDIUM
    assert registry.classify("120000", "v2").route == RiskRoute.MULTI_APPROVAL
    assert registry.classify("120000", "v1").route == RiskRoute.APPROVAL

    assert registry.activate("v2").version == "v2"
    intent = ActionIntent("ad_budget", ActionKind.WRITE, "8000")
    policy_v2 = decide_policy(intent, autonomy="autonomous", registry=registry)
    assert policy_v2.decision == PolicyDecision.APPROVAL and policy_v2.policy_version == "v2"

    registry.rollback("v1")
    assert registry.active_version == "v1"
    policy_v1 = decide_policy(intent, autonomy="autonomous", registry=registry)
    assert policy_v1.decision == PolicyDecision.AUTO and policy_v1.policy_version == "v1"
    assert registry.versions() == ("v1", "v2")
    with pytest.raises(ValueError):
        registry.register(PolicyVersion("v1"))
    with pytest.raises(ValueError):
        registry.get("nope")


# ---------------------------------------------------------------- 审批状态机
def _record(machine, approvers=("采购经理",), request_id="AP-1", amount="12000"):
    return machine.create_request(
        request_id=request_id, action_type="purchase_order", target="SKU-A",
        amount=amount, risk_level="medium", required_approvers=approvers, policy_version="v1",
    )


def test_approval_state_machine_happy_path():
    machine = ApprovalMachine()
    record = _record(machine)
    assert record.state == ApprovalState.DRAFT
    machine.submit(record, actor="planner")
    assert record.state == ApprovalState.PENDING
    machine.approve(record, approver="采购经理")
    assert record.state == ApprovalState.APPROVED
    machine.execute(record, actor="planner", execution_ref="ERP-PO-2026-0001")
    assert record.state == ApprovalState.EXECUTED
    assert record.execution_ref == "ERP-PO-2026-0001"
    assert [h["action"] for h in record.history] == ["create", "submit", "approve", "approved_all", "execute"]


def test_approval_illegal_transitions_raise():
    machine = ApprovalMachine()
    record = _record(machine)
    with pytest.raises(InvalidTransitionError):
        machine.approve(record, approver="采购经理")  # 未提交即审批
    with pytest.raises(InvalidTransitionError):
        machine.execute(record, actor="planner", execution_ref="X")  # 未批准即执行
    machine.submit(record, actor="planner")
    with pytest.raises(InvalidTransitionError):
        machine.submit(record, actor="planner")  # 重复提交
    with pytest.raises(InvalidTransitionError):
        machine.execute(record, actor="planner", execution_ref="X")  # PENDING 未批准即执行

    machine.approve(record, approver="采购经理")
    with pytest.raises(InvalidTransitionError):
        machine.execute(record, actor="planner", execution_ref=" ")  # 缺审批引用
    machine.execute(record, actor="planner", execution_ref="REF-1")
    with pytest.raises(InvalidTransitionError):
        machine.reject(record, actor="采购经理", reason="晚到驳回")  # 已执行不可驳回
    with pytest.raises(InvalidTransitionError):
        machine.approve(record, approver="采购经理")


def test_unauthorized_approver_raises_permission_denied():
    machine = ApprovalMachine()
    record = _record(machine)
    machine.submit(record, actor="planner")
    with pytest.raises(PermissionDeniedError):
        machine.approve(record, approver="路人甲")
    assert record.state == ApprovalState.PENDING and record.approved_by == []


def test_multi_approval_requires_all_chain_members():
    machine = ApprovalMachine()
    record = _record(machine, approvers=("采购经理", "财务", "负责人"), request_id="AP-MULTI", amount="600000")
    machine.submit(record, actor="planner")
    machine.approve(record, approver="财务")
    assert record.state == ApprovalState.PENDING and record.approved_by == ["财务"]
    machine.approve(record, approver="财务")  # 幂等
    assert record.approved_by == ["财务"]
    machine.approve(record, approver="采购经理")
    assert record.state == ApprovalState.PENDING
    machine.approve(record, approver="负责人")
    assert record.state == ApprovalState.APPROVED
    machine.execute(record, actor="planner", execution_ref="ERP-PO-2026-0002")
    assert record.state == ApprovalState.EXECUTED


def test_reject_any_stage_and_reason_required():
    machine = ApprovalMachine()
    record = _record(machine)
    assert record.state == ApprovalState.DRAFT
    machine.submit(record, actor="planner")
    with pytest.raises(PermissionDeniedError):
        machine.reject(record, actor="路人甲", reason="驳回")
    with pytest.raises(ValueError):
        machine.reject(record, actor="采购经理", reason=" ")
    machine.reject(record, actor="采购经理", reason="预算不足")
    assert record.state == ApprovalState.REJECTED and record.reject_reason == "预算不足"
    with pytest.raises(InvalidTransitionError):
        machine.submit(record, actor="planner")
    # APPROVED 仍可驳回（任一环节可 REJECTED）
    record2 = _record(machine, request_id="AP-2")
    machine.submit(record2, actor="planner")
    machine.approve(record2, approver="采购经理")
    machine.reject(record2, actor="采购经理", reason="复核不通过")
    assert record2.state == ApprovalState.REJECTED


# ---------------------------------------------------------------- 动作账本
def _fixed_clock(moment):
    return lambda: moment


def test_ledger_stamps_policy_version_and_aggregates():
    t0 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    ledger = ActionLedger(clock=_fixed_clock(t0))
    registry = PolicyRegistry()
    registry.register(PolicyVersion("v2", auto_below=Decimal("5000"), multi_above=Decimal("100000")))

    po = ActionIntent("purchase_order", ActionKind.WRITE, "12000", idempotency_key="K-1", target="SKU-A")
    decision = decide_policy(po, autonomy="semi", registry=registry)
    rec = ledger.record_policy_outcome(po, decision, result="pending_approval", actor="planner", approval_ref="AP-1")
    assert rec.policy_version == "v1" and rec.risk_level == "medium"
    assert rec.idempotency_key == "K-1" and rec.approval_ref == "AP-1"
    assert rec.result == "pending_approval" and rec.amount == Decimal("12000")

    pay = ActionIntent("supplier_payment", ActionKind.PAYMENT, "600000", target="SUP-A")
    pay_decision = decide_policy(pay, autonomy="semi", registry=registry, version="v2")
    rec_pay = ledger.record_policy_outcome(pay, pay_decision, result="denied", actor="buyer")
    assert rec_pay.policy_version == "v2" and rec_pay.result == "denied"

    ad = ActionIntent("ad_experiment", ActionKind.WRITE, "500", target="CMP-1")
    ad_decision = decide_policy(ad, autonomy="autonomous", registry=registry)
    ledger.record_policy_outcome(ad, ad_decision, result="auto", actor="planner")

    assert len(ledger) == 3
    agg = ledger.aggregate()
    assert agg["total"] == 3
    assert agg["by_result"] == {"pending_approval": 1, "denied": 1, "auto": 1}
    assert agg["by_risk"] == {"medium": 1, "high": 1, "low": 1}
    assert ledger.aggregate(result="denied")["total"] == 1
    assert ledger.aggregate(policy_version="v2")["total"] == 1
    assert ledger.aggregate(action_type="purchase_order", target="SKU-A")["total"] == 1
    assert ledger.list_records(risk_level="low")[0].action_type == "ad_experiment"


def test_ledger_time_filter_and_serialization():
    base = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    ledger = ActionLedger(clock=_fixed_clock(base))
    ledger.append(action_type="a", target="X", risk_level="low", result="auto", policy_version="v1", created_at=base - timedelta(days=2))
    ledger.append(action_type="a", target="X", risk_level="low", result="auto", policy_version="v1", created_at=base)
    ledger.append(action_type="b", target="Y", risk_level="high", result="denied", policy_version="v1", created_at=base + timedelta(days=2))
    window = ledger.list_records(created_from=base - timedelta(days=1), created_to=base + timedelta(days=1))
    assert len(window) == 1 and window[0].target == "X"
    assert all(r.created_at is not None for r in ledger.all_records())
    payload = ledger.all_records()[0].to_dict()
    assert {"action_type", "target", "risk_level", "result", "approval_ref", "idempotency_key", "policy_version", "created_at"} <= set(payload)
    assert payload["created_at"].startswith("2026-12-22T10:00:00")


# ---------------------------------------------------------------- RBAC
def test_rbac_role_permissions():
    assert allowed_operations(Role.PLANNER) == frozenset({Operation.RUN, Operation.RESUME, Operation.READ})
    assert allowed_operations("buyer") == frozenset({Operation.RUN, Operation.READ})
    assert allowed_operations(Role.VIEWER) == frozenset({Operation.READ})

    require_permission("planner", "run")
    require_permission("planner", "resume")
    require_permission("buyer", "run")
    require_permission("viewer", "read")
    with pytest.raises(PermissionDeniedError):
        require_permission("buyer", "resume")
    with pytest.raises(PermissionDeniedError):
        require_permission("viewer", "run")
    with pytest.raises(PermissionDeniedError):
        require_permission("viewer", "resume")
    with pytest.raises(PermissionDeniedError):
        require_permission("unknown", "read")
    assert can("buyer", "run") is True
    assert can("buyer", "resume") is False
    assert can("nobody", "read") is False
