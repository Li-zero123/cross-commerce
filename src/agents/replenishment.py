"""自动补货 Agent 端到端编排（FR-019 ~ FR-041）。

链路：输入加载 → 确定性补货计算 → 停止条件短路 → 供应商合规过滤与加权评分 →
策略判定 → 本地草稿（幂等）→ 审批单（状态机）→ 检查点（PENDING_APPROVAL）→
人工审批 → resume（写侧不启用，仅本地回执）→ 到货跟踪 → 动作账本与解释。

安全底线：不调用任何 ERP 写接口；付款始终 deny；缺数据即停；不擅自减量。
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping
from uuid import uuid4

from src.agents.replenishment_inputs import ReplenishmentInputs
from src.control.approvals import ApprovalMachine, ApprovalRecord, ApprovalState
from src.control.ledger import ActionLedger
from src.control.policy import (
    ActionIntent,
    ActionKind,
    AutonomyLevel,
    PolicyRegistry,
    PolicyResult,
    decide_policy,
)
from src.control.rbac import require_permission
from src.domain.errors import DomainError, IdempotencyConflictError
from src.domain.models import DraftReceipt
from src.rules.replenishment import ReplenishmentResult, compute_replenishment
from src.rules.suppliers import SupplierSelection, select_supplier

RUN_STATUSES = ("OK", "STOPPED", "PENDING_APPROVAL", "APPROVED", "REJECTED", "EXECUTED_LOCAL", "FAILED")


@dataclass(frozen=True)
class PipelineStep:
    name: str
    status: str  # OK | STOPPED | PENDING | SKIPPED | FAILED
    detail: str


@dataclass
class ReplenishmentRun:
    run_id: str
    sku: str
    as_of: date
    source: str
    status: str
    stop_code: str | None = None
    stop_message: str | None = None
    decision_metrics: dict[str, Any] = field(default_factory=dict)
    inventory_facts: dict[str, Any] = field(default_factory=dict)
    result: ReplenishmentResult | None = None
    supplier_selection: SupplierSelection | None = None
    policy_result: PolicyResult | None = None
    draft_receipt: DraftReceipt | None = None
    approval: ApprovalRecord | None = None
    tracking: dict[str, Any] | None = None
    steps: tuple[PipelineStep, ...] = ()
    explanation: str = ""
    ledger_records: tuple[dict[str, Any], ...] = ()
    checkpoint_state: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None
    role: str = "planner"
    autonomy: str = "semi"

    @property
    def stopped(self) -> bool:
        return self.status == "STOPPED"


@dataclass(frozen=True)
class Checkpoint:
    run_id: str
    state: str
    updated_at: str
    run: ReplenishmentRun


class CheckpointStore:
    """运行检查点（内存态）：审批未完成时保持 PENDING_APPROVAL，支持按 run_id 恢复。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, Checkpoint] = {}

    def save(self, run: ReplenishmentRun, state: str) -> Checkpoint:
        cp = Checkpoint(
            run_id=run.run_id,
            state=state,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            run=run,
        )
        with self._lock:
            self._items[run.run_id] = cp
        return cp

    def get(self, run_id: str) -> Checkpoint | None:
        with self._lock:
            return self._items.get(run_id)

    def list(self, state: str | None = None) -> list[Checkpoint]:
        with self._lock:
            items = list(self._items.values())
        if state is not None:
            items = [c for c in items if c.state == state]
        return list(reversed(items))


def _fmt(value: Any) -> str:
    if value is None:
        return "未知"
    return str(value)


def _tracking_for(inputs: ReplenishmentInputs, winner: Any) -> dict[str, Any]:
    eta = inputs.as_of + timedelta(days=int(winner.lead_days))
    return {
        "eta": eta.isoformat(),
        "state": "arrived" if eta <= inputs.as_of else "scheduled",
        "lead_days": int(winner.lead_days),
        "basis": "ETA = 下单日(as_of) + 供应商交期；写侧未启用，仅为计划跟踪",
    }


def _state_from_approval(approval: ApprovalRecord | None) -> str:
    if approval is None:
        return "PENDING_APPROVAL"
    return {
        ApprovalState.DRAFT: "PENDING_APPROVAL",
        ApprovalState.PENDING: "PENDING_APPROVAL",
        ApprovalState.APPROVED: "APPROVED",
        ApprovalState.REJECTED: "REJECTED",
        ApprovalState.EXECUTED: "EXECUTED_LOCAL",
    }[approval.state]


def explain_run(run: ReplenishmentRun) -> str:
    """FR-041：确定性字段拼装解释，只解释、不演算、不改变任何数字或结论。"""
    m = run.decision_metrics
    if run.stopped:
        return (
            f"[{run.sku} @ {run.as_of.isoformat()}] 已停止（{run.stop_code}）：{run.stop_message}。"
            "按「遇阻即停、不擅自减量、不编造数值」执行，未生成采购草稿。"
        )
    sup = run.supplier_selection.recommended if run.supplier_selection else None
    parts = [
        f"[{run.sku} @ {run.as_of.isoformat()}] 日均销量 {_fmt(m.get('daily_avg'))} 件/天，"
        f"目标到仓日 {_fmt(m.get('target_arrival_date'))}，"
        f"目标库存 {_fmt(m.get('target_qty'))} 件 = 日均销量 ×（交期 + 安全天数）。",
        f"可售现存 {_fmt(run.inventory_facts.get('on_hand'))} + FBA {_fmt(run.inventory_facts.get('fba'))} "
        f"+ 有效在途 {_fmt(m.get('effective_in_transit'))}，"
        f"净缺口 {_fmt(m.get('net_gap'))} 件，按 MOQ 下限与箱规取整后建议补货 {_fmt(m.get('suggested_qty'))} 件，"
        f"货值 {_fmt(m.get('cargo_value'))} CNY。",
        f"库存事实：预留 {_fmt(run.inventory_facts.get('reserved'))}、不可用 {_fmt(run.inventory_facts.get('unavailable'))}；"
        "二者是账面占用与不可售参照，不参与净缺口扣减。",
    ]
    if sup:
        parts.append(
            f"推荐供应商 {sup.supplier_code}（{sup.supplier_name}，综合得分 {sup.composite_score}）："
            + "；".join(run.supplier_selection.reasons)
        )
    parts.append(
        f"金额档位审批路由 {_fmt(m.get('approval_route'))}；控制面策略判定 {_fmt(m.get('policy_decision'))}"
        f"（策略版本 {_fmt(m.get('policy_version'))}），采购单为不可撤销写操作，必须人工审批。"
    )
    if run.draft_receipt:
        parts.append(f"已生成本地草稿 {run.draft_receipt.receipt_id} 与审批单，写侧未启用，不向 ERP 落真实采购单。")
    if run.tracking:
        parts.append(f"到货跟踪：预计 {run.tracking.get('eta')}，状态 {run.tracking.get('state')}。")
    return " ".join(parts)


class ReplenishmentAgent:
    def __init__(
        self,
        *,
        ledger: ActionLedger | None = None,
        approvals: ApprovalMachine | None = None,
        drafts: Any | None = None,
        policy_registry: PolicyRegistry | None = None,
        checkpoints: CheckpointStore | None = None,
        write_side_enabled: bool = False,
    ) -> None:
        self.ledger = ledger or ActionLedger()
        self.approvals = approvals or ApprovalMachine()
        self.drafts = drafts
        self.policy_registry = policy_registry or PolicyRegistry()
        self.checkpoints = checkpoints or CheckpointStore()
        self.write_side_enabled = write_side_enabled
        self._approval_by_draft: dict[str, ApprovalRecord] = {}

    # ------------------------------------------------------------ 内部工具
    def _sync_ledger(self, run: ReplenishmentRun) -> None:
        run.ledger_records = tuple(r.to_dict() for r in self.ledger.all_records())

    def _draft_by_key(self, idempotency_key: str | None) -> DraftReceipt | None:
        if not idempotency_key or self.drafts is None:
            return None
        for receipt in self.drafts.list("purchase_order"):
            if receipt.idempotency_key == idempotency_key:
                return receipt
        return None

    def _existing_draft_qty(self, idempotency_key: str | None) -> int | None:
        receipt = self._draft_by_key(idempotency_key)
        if receipt is None:
            return None
        qty = receipt.payload.get("suggested_qty")
        try:
            return int(qty) if qty is not None else None
        except (TypeError, ValueError):
            return None

    def _record_outcome(
        self,
        run: ReplenishmentRun,
        intent: ActionIntent,
        policy: PolicyResult,
        *,
        result: str,
        approval_ref: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self.ledger.record_policy_outcome(
            intent, policy, result=result, actor=run.role, approval_ref=approval_ref,
            detail={"run_id": run.run_id, "sku": run.sku, **(detail or {})},
        )
        self._sync_ledger(run)

    def _finish(
        self, run: ReplenishmentRun, state: str, steps: list[PipelineStep]
    ) -> ReplenishmentRun:
        run.steps = tuple(steps)
        run.status = state
        run.checkpoint_state = state
        run.explanation = explain_run(run)
        self.checkpoints.save(run, state)
        return run

    # ------------------------------------------------------------ 主运行
    def run(
        self,
        inputs: ReplenishmentInputs,
        *,
        role: str = "planner",
        autonomy: AutonomyLevel | str = "semi",
        idempotency_key: str | None = None,
        policy_version: str | None = None,
    ) -> ReplenishmentRun:
        require_permission(role, "run")
        policy = self.policy_registry.get(policy_version) if policy_version else self.policy_registry.active()
        key = idempotency_key or f"PO-{inputs.sku}-{inputs.as_of.isoformat()}"
        run = ReplenishmentRun(
            run_id=f"RUN-{uuid4().hex[:12].upper()}",
            sku=inputs.sku,
            as_of=inputs.as_of,
            source=inputs.source,
            status="OK",
            role=role,
            autonomy=str(autonomy),
            idempotency_key=key,
            evidence=dict(inputs.evidence),
        )
        steps: list[PipelineStep] = []
        intent = ActionIntent(
            "purchase_order", ActionKind.WRITE, Decimal("0"),
            irreversible=True, idempotency_key=key, target=inputs.sku,
        )

        # 1) 输入加载与快照
        steps.append(
            PipelineStep(
                "load_inputs", "OK",
                f"source={inputs.source}；销量窗口 {len(inputs.sales_windows)}；库存行 {len(inputs.inventory.records)}；报价 {len(inputs.offers)}",
            )
        )
        run.inventory_facts = inputs.inventory.as_metrics()

        # 2) 确定性补货计算 + 停止条件
        calc = compute_replenishment(
            as_of=inputs.as_of,
            sales_windows=inputs.sales_windows,
            on_hand=inputs.inventory.on_hand,
            fba=inputs.inventory.fba,
            shipments=inputs.shipments,
            lead_days=inputs.lead_days,
            safety_days=inputs.safety_days,
            moq=inputs.moq,
            carton_qty=inputs.carton_qty,
            unit_cost=inputs.unit_cost,
            budget_limit=inputs.budget_limit,
            idempotency_key=key,
            existing_draft_qty=self._existing_draft_qty(key),
            policy_version=policy,
        )
        run.result = calc
        run.decision_metrics = {
            "daily_avg": str(calc.daily_sales) if calc.daily_sales is not None else None,
            "target_arrival_date": calc.target_arrival_date.isoformat() if calc.target_arrival_date else None,
            "target_qty": str(calc.target_stock) if calc.target_stock is not None else None,
            "effective_in_transit": calc.effective_in_transit,
            "net_gap": str(calc.net_gap) if calc.net_gap is not None else None,
            "suggested_qty": calc.suggested_qty,
            "cargo_value": str(calc.order_value) if calc.order_value is not None else None,
            "status": "ok" if calc.status == "OK" else "stop",
            "approval_route": calc.approval_route,
            "stop_code": calc.stop_code,
            "stop_message": calc.stop_message,
            "policy_version": calc.policy_version,
            "moq": calc.moq,
            "carton_qty": calc.carton_qty,
            "unit_cost": str(calc.unit_cost) if calc.unit_cost is not None else None,
            "budget_limit": str(calc.budget_limit) if calc.budget_limit is not None else None,
        }
        if calc.stopped:
            run.stop_code, run.stop_message = calc.stop_code, calc.stop_message
            steps.append(PipelineStep("compute_replenishment", "STOPPED", f"{calc.stop_code}: {calc.stop_message}"))
            decision = decide_policy(intent, autonomy=autonomy, policy_version=policy)
            run.policy_result = decision
            self._record_outcome(run, intent, decision, result="stopped", detail={"stop_code": calc.stop_code})
            return self._finish(run, "STOPPED", steps)
        steps.append(
            PipelineStep(
                "compute_replenishment", "OK",
                f"日均 {calc.daily_sales}；目标 {calc.target_stock}；有效在途 {calc.effective_in_transit}；"
                f"净缺口 {calc.net_gap} → 建议 {calc.suggested_qty}；货值 {calc.order_value}",
            )
        )

        # 3) 供应商合规过滤 + 加权评分
        selection = select_supplier(inputs.offers)
        run.supplier_selection = selection
        if selection.status == "STOPPED":
            run.stop_code, run.stop_message = selection.stop_code, selection.stop_message
            steps.append(PipelineStep("select_supplier", "STOPPED", f"{selection.stop_code}: {selection.stop_message}"))
            decision = decide_policy(intent, autonomy=autonomy, policy_version=policy)
            run.policy_result = decision
            self._record_outcome(run, intent, decision, result="stopped", detail={"stop_code": selection.stop_code})
            return self._finish(run, "STOPPED", steps)
        winner = selection.recommended
        assert winner is not None
        steps.append(
            PipelineStep(
                "select_supplier", "OK",
                f"合规 {len(selection.ranked)} 家，剔除 {len(selection.excluded_non_compliant)} 家；推荐 {winner.supplier_code}（{winner.composite_score} 分）",
            )
        )

        # 4) 策略判定（采购单不可撤销 → 必然审批）
        intent = ActionIntent(
            "purchase_order", ActionKind.WRITE, calc.order_value,
            irreversible=True, idempotency_key=key, target=inputs.sku,
        )
        decision = decide_policy(intent, autonomy=autonomy, policy_version=policy)
        run.policy_result = decision
        run.decision_metrics["policy_decision"] = decision.decision.value
        run.decision_metrics["policy_reason"] = decision.reason
        run.decision_metrics["required_approvers"] = list(decision.approvers)
        steps.append(
            PipelineStep("decide_policy", "OK", f"{decision.decision.value}；审批人 {decision.approvers or '无'}；{decision.reason}")
        )

        # 5) 本地采购草稿（写侧不启用，永不调用 ERP）
        payload: dict[str, Any] = {
            "sku": inputs.sku,
            "as_of": inputs.as_of.isoformat(),
            "supplier_code": winner.supplier_code,
            "supplier_name": winner.supplier_name,
            "suggested_qty": calc.suggested_qty,
            "unit_price": str(winner.price),
            "unit_cost": str(calc.unit_cost),
            "cargo_value": str(calc.order_value),
            "approval_route": calc.approval_route,
            "policy_decision": decision.decision.value,
            "policy_version": decision.policy_version,
            "target_arrival_date": calc.target_arrival_date.isoformat(),
            "write_side_enabled": False,
        }
        payload_hash = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        existing = self._draft_by_key(key)
        if existing is not None and existing.payload_hash == payload_hash:
            run.draft_receipt = existing
            approval = self._approval_by_draft.get(existing.receipt_id)
            run.approval = approval
            steps.append(PipelineStep("create_draft", "OK", f"幂等命中，复用既有草稿 {existing.receipt_id}（不重复建单）"))
            run.tracking = _tracking_for(inputs, winner)
            state = _state_from_approval(approval)
            self.ledger.append(
                action_type="purchase_order", target=inputs.sku,
                risk_level=decision.risk_level.value, result="idempotent_hit",
                policy_version=decision.policy_version, approval_ref=approval.request_id if approval else None,
                idempotency_key=key, actor=role, amount=calc.order_value,
                detail={"run_id": run.run_id, "draft_receipt": existing.receipt_id},
            )
            self._sync_ledger(run)
            return self._finish(run, state, steps)
        try:
            receipt = self.drafts.save("purchase_order", payload, idempotency_key=key) if self.drafts else None
        except IdempotencyConflictError as exc:
            run.stop_code, run.stop_message = "idempotency_conflict", str(exc)
            steps.append(PipelineStep("create_draft", "STOPPED", str(exc)))
            self._record_outcome(run, intent, decision, result="stopped", detail={"stop_code": "idempotency_conflict"})
            return self._finish(run, "STOPPED", steps)
        run.draft_receipt = receipt
        steps.append(PipelineStep("create_draft", "OK", f"本地草稿 {receipt.receipt_id if receipt else '未配置草稿仓储'}（不写 ERP）"))

        # 6) 审批单创建并提交（DRAFT → PENDING）
        required = decision.approvers or ("采购经理",)
        approval_id = f"AP-{receipt.receipt_id if receipt else uuid4().hex[:12].upper()}"
        record = self.approvals.create_request(
            request_id=approval_id,
            action_type="purchase_order",
            target=inputs.sku,
            amount=calc.order_value,
            risk_level=decision.risk_level.value,
            required_approvers=required,
            policy_version=decision.policy_version,
        )
        self.approvals.submit(record, actor=role)
        run.approval = record
        if receipt is not None:
            self._approval_by_draft[receipt.receipt_id] = record
        steps.append(PipelineStep("create_approval", "PENDING", f"{approval_id} → PENDING；审批链 {required}"))

        # 7) 到货跟踪（FR-037）
        run.tracking = _tracking_for(inputs, winner)

        self._record_outcome(
            run, intent, decision, result="pending_approval",
            approval_ref=approval_id, detail={"draft_receipt": receipt.receipt_id if receipt else None},
        )
        return self._finish(run, "PENDING_APPROVAL", steps)

    # ------------------------------------------------------------ 审批与恢复
    def _load(self, run_id: str) -> ReplenishmentRun:
        cp = self.checkpoints.get(run_id)
        if cp is None:
            raise DomainError(f"运行检查点不存在: {run_id}")
        return replace(cp.run)

    def _save(self, run: ReplenishmentRun, state: str, detail: str, step_name: str) -> ReplenishmentRun:
        run.status = state
        run.checkpoint_state = state
        run.steps = (*run.steps, PipelineStep(step_name, "OK" if state != "REJECTED" else "STOPPED", detail))
        run.explanation = explain_run(run)
        self.checkpoints.save(run, state)
        return run

    def approve(self, run_id: str, *, approver: str) -> ReplenishmentRun:
        run = self._load(run_id)
        if run.approval is None:
            raise DomainError(f"运行 {run_id} 无审批单")
        self.approvals.approve(run.approval, approver=approver)
        self._sync_ledger(run)
        state = "APPROVED" if run.approval.state == ApprovalState.APPROVED else "PENDING_APPROVAL"
        return self._save(
            run, state,
            f"{approver} 批准；已批准 {run.approval.approved_by}/{list(run.approval.required_approvers)}；当前 {run.approval.state.value}",
            "approve",
        )

    def reject(self, run_id: str, *, actor: str, reason: str) -> ReplenishmentRun:
        run = self._load(run_id)
        if run.approval is None:
            raise DomainError(f"运行 {run_id} 无审批单")
        self.approvals.reject(run.approval, actor=actor, reason=reason)
        self.ledger.append(
            action_type="purchase_order", target=run.sku,
            risk_level=run.policy_result.risk_level.value if run.policy_result else "medium",
            result="rejected", policy_version=run.policy_result.policy_version if run.policy_result else "v1",
            approval_ref=run.approval.request_id, idempotency_key=run.idempotency_key,
            actor=actor, amount=run.approval.amount,
            detail={"run_id": run.run_id, "reason": run.approval.reject_reason},
        )
        self._sync_ledger(run)
        return self._save(run, "REJECTED", f"{actor} 驳回：{reason}", "reject")

    def resume(self, run_id: str, *, role: str = "planner") -> ReplenishmentRun:
        """FR-035：审批通过后恢复续跑。写侧不启用 → 只生成本地回执，绝不调用 ERP 写接口。"""
        require_permission(role, "resume")
        run = self._load(run_id)
        if run.approval is None or run.approval.state != ApprovalState.APPROVED:
            raise DomainError(f"运行 {run_id} 尚未全部批准，不能 resume")
        if run.draft_receipt is None:
            raise DomainError(f"运行 {run_id} 无本地草稿，不能 resume")
        ref = f"LOCAL-DRAFT-ONLY-{run.draft_receipt.receipt_id}"
        if self.write_side_enabled:
            raise DomainError("本期写侧已冻结：即使配置开启，也不会调用 ERP 采购写接口")
        self.ledger.append(
            action_type="purchase_order", target=run.sku,
            risk_level=run.policy_result.risk_level.value if run.policy_result else "medium",
            result="executed_local", policy_version=run.policy_result.policy_version if run.policy_result else "v1",
            approval_ref=run.approval.request_id, idempotency_key=run.idempotency_key,
            actor=role, amount=run.approval.amount,
            detail={"run_id": run.run_id, "execution_ref": ref, "write_side_enabled": False,
                    "note": "审批链完成；写侧未启用，未向 ERP 生成真实采购单"},
        )
        self._sync_ledger(run)
        return self._save(run, "EXECUTED_LOCAL", f"审批通过，本地回执 {ref}（未写 ERP）", "resume")
