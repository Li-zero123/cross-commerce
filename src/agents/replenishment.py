"""智能供应链 Agent · 自动补货端到端编排（FR-019 ~ FR-041）。

链路：输入加载 → 销量预测/确定性补货计算 → 停止条件短路 → 供应商合规过滤与加权评分 →
策略判定 → 本地草稿 + 采购单（幂等）→ 审批单（状态机）→ 检查点（PENDING_APPROVAL）→
人工审批 → resume（写回：权威校验 → 打桩写入回执 → 审批单 EXECUTED）→ 到货跟踪 →
动作账本与解释。

事实约束与安全底线：
- 本期只接入 ERP 只读 GET 契约（OpenAPI 虽列写接口但本项目未启用写侧）：写回按 ACC-015「ERP 写入（打桩）」使用
  `LocalStubPurchaseOrderWriter`，回执明示 `erp_written=False`，不伪装真实 ERP 写入；
- 同一环节失败（校验拒绝 / 写回异常 / 管道异常）→ 落 FAILED 并短路（FR-034）；
- 付款始终 deny；缺数据即停；不擅自减量；同幂等键重复提交不产生副作用（ACC-025）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping
from uuid import uuid4

from src.observability import timed
from src.adapters.purchase_order_writer import LocalStubPurchaseOrderWriter
from src.agents.replenishment_codec import decode_run, encode_run
from src.agents.replenishment_inputs import ReplenishmentInputs
from src.agents.run_index import supply_run_record
from src.control.approvals import ApprovalMachine, ApprovalRecord, ApprovalState
from src.control.ledger import ActionLedger
from src.control.policy import (
    ActionIntent,
    ActionKind,
    AutonomyLevel,
    PolicyDecision,
    PolicyRegistry,
    PolicyResult,
    decide_policy,
)
from src.control.rbac import require_permission
from src.domain.errors import DomainError, IdempotencyConflictError
from src.domain.models import DraftReceipt, PurchaseOrder
from src.rules.activities import uncovered_promo_spikes
from src.rules.forecast import SalesForecast, forecast_sales
from src.rules.purchase_orders import validate_purchase_order
from src.rules.replenishment import ReplenishmentResult, compute_replenishment
from src.rules.suppliers import SupplierSelection, select_supplier

RUN_STATUSES = (
    "OK", "STOPPED", "PENDING_APPROVAL", "APPROVED", "REJECTED", "EXECUTED_LOCAL", "EXECUTED", "FAILED",
)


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
    forecast: SalesForecast | None = None
    supplier_selection: SupplierSelection | None = None
    policy_result: PolicyResult | None = None
    draft_receipt: DraftReceipt | None = None
    approval: ApprovalRecord | None = None
    purchase_order: PurchaseOrder | None = None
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
    """运行检查点：内存 + 可选 JSON 持久化（传入 store 即落盘）；
    审批未完成时保持 PENDING_APPROVAL，支持按 run_id 恢复。"""

    def __init__(self, store: Any | None = None) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._items: dict[str, Checkpoint] = {}
        if store is not None:
            for raw in store.list_checkpoints():
                cp = self._decode_checkpoint(raw)
                if cp is not None:
                    self._items[cp.run_id] = cp

    @staticmethod
    def _decode_checkpoint(raw: Mapping[str, Any]) -> Checkpoint | None:
        run_raw = raw.get("run")
        if not isinstance(run_raw, Mapping):
            return None
        try:
            run = decode_run(run_raw)
        except Exception:  # noqa: BLE001 - 跳过损坏检查点，不影响其他运行
            return None
        return Checkpoint(
            run_id=str(raw.get("run_id") or run.run_id),
            state=str(raw.get("state") or run.status),
            updated_at=str(raw.get("updated_at") or ""),
            run=run,
        )

    def save(self, run: ReplenishmentRun, state: str) -> Checkpoint:
        cp = Checkpoint(
            run_id=run.run_id,
            state=state,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            run=run,
        )
        with self._lock:
            self._items[run.run_id] = cp
        if self._store is not None:
            self._store.save_checkpoint(
                cp.run_id,
                {
                    "run_id": cp.run_id,
                    "state": cp.state,
                    "updated_at": cp.updated_at,
                    "run": encode_run(run),
                },
            )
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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _tracking_for(
    as_of: date,
    lead_days: int,
    *,
    po_no: str | None = None,
    check_date: date | None = None,
    confirmed_by: str | None = None,
    note: str | None = None,
    basis: str | None = None,
) -> dict[str, Any]:
    """FR-037 到货跟踪：ETA = 下单日(as_of) + 供应商交期；已到（日期达到 ETA 或 ERP 实绩确认）则 arrived。"""
    eta = as_of + timedelta(days=int(lead_days))
    checked = check_date or as_of
    if confirmed_by:
        state = "arrived"
        resolved_basis = basis or f"ERP 实绩确认到货（{confirmed_by}）"
    elif checked >= eta:
        state = "arrived"
        resolved_basis = basis or "检查日期已达到/超过 ETA（已到则 arrived）"
    else:
        state = "scheduled"
        resolved_basis = basis or "ETA = 下单日(as_of) + 供应商交期；审批通过 resume 后写入并跟踪到货"
    out: dict[str, Any] = {
        "po_no": po_no,
        "eta": eta.isoformat(),
        "state": state,
        "lead_days": int(lead_days),
        "checked_at": checked.isoformat(),
        "confirmed_by": confirmed_by,
        "basis": resolved_basis,
    }
    if note:
        out["note"] = note
    return out


def _state_from_approval(approval: ApprovalRecord | None) -> str:
    if approval is None:
        return "PENDING_APPROVAL"
    return {
        ApprovalState.DRAFT: "PENDING_APPROVAL",
        ApprovalState.PENDING: "PENDING_APPROVAL",
        ApprovalState.APPROVED: "APPROVED",
        ApprovalState.REJECTED: "REJECTED",
        ApprovalState.EXECUTED: "EXECUTED",
    }[approval.state]


def explain_run(run: ReplenishmentRun) -> str:
    """FR-041：确定性字段拼装解释，只解释、不演算、不改变任何数字或结论。"""
    m = run.decision_metrics
    if run.stopped:
        return (
            f"[{run.sku} @ {run.as_of.isoformat()}] 已停止（{run.stop_code}）：{run.stop_message}。"
            "按「遇阻即停、不擅自减量、不编造数值」执行，未生成采购草稿。"
        )
    if run.status == "FAILED" and run.stop_code and run.draft_receipt is None:
        return (
            f"[{run.sku} @ {run.as_of.isoformat()}] 运行失败（{run.stop_code}）：{run.stop_message}。"
            "按 FR-034 逐级短路，未生成采购单写入。"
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
    if run.forecast is not None:
        fc = run.forecast
        if fc.ok:
            parts.append(
                f"销量预测基线 {fc.baseline_daily} 件/天（趋势 {fc.trend}，置信度 {fc.confidence}，"
                f"区间 {fc.low_daily}~{fc.high_daily}）；"
                + (
                    "本次目标库存按预测基线计算。"
                    if m.get("daily_avg_source") == "forecast_baseline"
                    else "本次目标库存仍按规格最长窗口日均计算。"
                )
            )
        else:
            parts.append(f"销量预测：未知（{fc.reason}），不改变本次补货计算口径。")
    if sup:
        parts.append(
            f"推荐供应商 {sup.supplier_code}（{sup.supplier_name}，综合得分 {sup.composite_score}）："
            + "；".join(run.supplier_selection.reasons)
        )
    parts.append(
        f"金额档位审批路由 {_fmt(m.get('approval_route'))}；控制面策略判定 {_fmt(m.get('policy_decision'))}"
        f"（策略版本 {_fmt(m.get('policy_version'))}），采购单为不可撤销写操作，必须人工审批。"
    )
    ev = run.evidence or {}
    if ev.get("activity_excluded_orders"):
        parts.append(
            f"活动日历剔除 {ev.get('activity_excluded_orders')} 单 / {ev.get('activity_excluded_units')} 件"
            "（活动峰值不计入自然销售窗口）。"
        )
    elif ev.get("activity_calendar_status") in ("missing", "error"):
        parts.append("活动日历缺失或损坏，活动峰值未剔除（已在证据中标注）。")
    if run.draft_receipt:
        approval_ref = run.approval.request_id if run.approval else "—"
        parts.append(
            f"已生成本地草稿 {run.draft_receipt.receipt_id} 与审批单 {approval_ref}；"
            "审批通过前不写入；resume 后生成 PO 并写回"
            "（写侧关闭时为本地打桩，非真实 ERP 写入；写侧开启时真实写入 ERP 并返回 ERP 单据号）。"
        )
    order = run.purchase_order
    if order is not None:
        receipt = order.write_receipt or {}
        if order.status == "confirmed":
            parts.append(
                f"采购单 {order.po_no} 状态 confirmed（写入模式 {order.write_mode}，"
                f"erp_written={bool(receipt.get('erp_written'))}，"
                f"审批单状态 {run.approval.state.value if run.approval else '—'}）。"
            )
        elif order.status in ("failed", "rejected"):
            parts.append(
                f"采购单状态 {order.status}：{receipt.get('message') or run.stop_message or '—'}。"
            )
    if run.tracking:
        parts.append(
            f"到货跟踪：{run.tracking.get('po_no') or '采购单未写入'}，预计 {run.tracking.get('eta')}，"
            f"状态 {run.tracking.get('state')}。"
        )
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
        purchase_writer: Any | None = None,
        run_store: Any | None = None,
    ) -> None:
        self.ledger = ledger if ledger is not None else ActionLedger()
        self.approvals = approvals if approvals is not None else ApprovalMachine()
        self.drafts = drafts
        self.policy_registry = policy_registry if policy_registry is not None else PolicyRegistry()
        self.checkpoints = checkpoints or CheckpointStore()
        self.write_side_enabled = write_side_enabled
        self.purchase_writer = purchase_writer if purchase_writer is not None else LocalStubPurchaseOrderWriter()
        self.run_store = run_store
        self._po_lock = threading.RLock()
        self._approval_by_draft: dict[str, ApprovalRecord] = {}
        # 重启恢复：按检查点重建「草稿 → 审批单」索引，保证同幂等键重跑复用同一审批单
        for cp in self.checkpoints.list():
            run = cp.run
            if run.draft_receipt is not None and run.approval is not None:
                self._approval_by_draft.setdefault(run.draft_receipt.receipt_id, run.approval)

    # ------------------------------------------------------------ 内部工具
    def _sync_ledger(self, run: ReplenishmentRun) -> None:
        run.ledger_records = tuple(r.to_dict() for r in self.ledger.all_records())

    def _record_run_index(self, run: ReplenishmentRun) -> None:
        """写入跨 Agent 运行索引（辅助展示；失败不影响主流程与检查点）。"""
        if self.run_store is None or not hasattr(self.run_store, "save_run_record"):
            return
        try:
            self.run_store.save_run_record(supply_run_record(run))
        except Exception:  # noqa: BLE001 - 索引为辅助能力，不阻断补货主流程
            pass

    def _draft_by_key(self, idempotency_key: str | None) -> DraftReceipt | None:
        if not idempotency_key or self.drafts is None:
            return None
        for receipt in self.drafts.list("purchase_order"):
            if receipt.idempotency_key == idempotency_key:
                return receipt
        return None

    def _run_by_draft(self, receipt_id: str) -> ReplenishmentRun | None:
        matches = [
            cp for cp in self.checkpoints.list()
            if cp.run.draft_receipt is not None and cp.run.draft_receipt.receipt_id == receipt_id
        ]
        if not matches:
            return None
        return max(matches, key=lambda cp: cp.updated_at).run

    def _existing_draft_qty(self, idempotency_key: str | None) -> int | None:
        receipt = self._draft_by_key(idempotency_key)
        if receipt is None:
            return None
        qty = receipt.payload.get("suggested_qty")
        try:
            return int(qty) if qty is not None else None
        except (TypeError, ValueError):
            return None

    def _allocate_po_no(self, as_of: date) -> str:
        """同幂等键只生成一次 PO 号：已分配则复用；否则按年度序号分配（跨检查点持久）。"""
        prefix = f"PO-{as_of.year}-"
        max_seq = 0
        for cp in self.checkpoints.list():
            order = getattr(cp.run, "purchase_order", None)
            po_no = getattr(order, "po_no", None) if order is not None else None
            if po_no and str(po_no).startswith(prefix):
                tail = str(po_no)[len(prefix):]
                if tail.isdigit():
                    max_seq = max(max_seq, int(tail))
        return f"{prefix}{max_seq + 1:04d}"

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

    def _policy_meta(self, run: ReplenishmentRun) -> tuple[str, str]:
        if run.policy_result is not None:
            return run.policy_result.risk_level.value, run.policy_result.policy_version
        if run.approval is not None:
            return run.approval.risk_level, run.approval.policy_version
        return "medium", self.policy_registry.active_version

    def _append_purchase_ledger(
        self,
        run: ReplenishmentRun,
        *,
        result: str,
        actor: str,
        detail: Mapping[str, Any],
        approval_ref: str | None = None,
        amount: Decimal | None = None,
    ) -> None:
        risk, version = self._policy_meta(run)
        self.ledger.append(
            action_type="purchase_order",
            target=run.sku,
            risk_level=risk,
            result=result,
            policy_version=version,
            approval_ref=approval_ref if approval_ref is not None else (
                run.approval.request_id if run.approval is not None else None
            ),
            idempotency_key=run.idempotency_key,
            actor=actor,
            amount=amount if amount is not None else (
                run.approval.amount if run.approval is not None else None
            ),
            detail={"run_id": run.run_id, **dict(detail)},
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
        self._record_run_index(run)
        return run

    def _finish_append(
        self,
        run: ReplenishmentRun,
        state: str,
        *,
        name: str | None,
        status: str,
        detail: str,
    ) -> ReplenishmentRun:
        steps = list(run.steps)
        if name:
            steps.append(PipelineStep(name, status, detail))
        return self._finish(run, state, steps)

    def _fail_run(
        self,
        run: ReplenishmentRun,
        *,
        code: str,
        message: str,
        policy_version: str,
        steps: list[PipelineStep] | None = None,
    ) -> ReplenishmentRun:
        """FR-034：环节失败 → 落 FAILED 并逐级短路，不继续后续环节。"""
        run.stop_code = code
        run.stop_message = message
        risk, version = self._policy_meta(run)
        if run.policy_result is None:
            version = policy_version or version
        try:
            self.ledger.append(
                action_type="purchase_order",
                target=run.sku,
                risk_level=risk if run.policy_result or run.approval else "medium",
                result="failed",
                policy_version=version,
                approval_ref=run.approval.request_id if run.approval else None,
                idempotency_key=run.idempotency_key,
                actor=run.role,
                amount=run.approval.amount if run.approval else None,
                detail={"run_id": run.run_id, "stop_code": code, "message": message},
            )
            self._sync_ledger(run)
        except Exception:  # noqa: BLE001 - 记账失败不掩盖原始失败原因
            pass
        base = list(steps) if steps is not None else list(run.steps)
        base.append(PipelineStep("pipeline", "FAILED", f"{code}: {message}"))
        return self._finish(run, "FAILED", base)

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
        with timed("agent", "supply_chain", meta={"sku": inputs.sku, "role": str(role)}) as slot:
            run = self._run_impl(
                inputs, role=role, autonomy=autonomy,
                idempotency_key=idempotency_key, policy_version=policy_version,
            )
            slot["outcome"] = run.status
            if run.status == "FAILED":
                slot["status"] = "error"
            return run

    def _run_impl(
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
        evidence = dict(inputs.evidence)
        if inputs.supplier_master_codes:
            evidence["supplier_master_codes"] = list(inputs.supplier_master_codes)
            evidence.setdefault("supplier_master_source", "inputs")
        run = ReplenishmentRun(
            run_id=f"RUN-{uuid4().hex[:12].upper()}",
            sku=inputs.sku,
            as_of=inputs.as_of,
            source=inputs.source,
            status="OK",
            role=role,
            autonomy=str(autonomy),
            idempotency_key=key,
            evidence=evidence,
        )
        steps: list[PipelineStep] = []
        try:
            return self._execute_pipeline(
                run, inputs, steps, policy=policy, key=key, role=role, autonomy=autonomy
            )
        except Exception as exc:  # noqa: BLE001 - FR-034 任一环节失败 → FAILED 短路
            return self._fail_run(
                run, code="pipeline_error",
                message=f"{type(exc).__name__}: {exc}",
                policy_version=policy.version, steps=steps,
            )

    def _execute_pipeline(
        self,
        run: ReplenishmentRun,
        inputs: ReplenishmentInputs,
        steps: list[PipelineStep],
        *,
        policy: Any,
        key: str,
        role: str,
        autonomy: AutonomyLevel | str,
    ) -> ReplenishmentRun:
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

        # 2) 销量预测（确定性基线）+ 确定性补货计算 + 停止条件
        forecast = forecast_sales(inputs.sales_windows, daily_units=inputs.daily_units)
        run.forecast = forecast
        uncovered = uncovered_promo_spikes(forecast.anomalies, inputs.sku, inputs.activity_windows)
        if uncovered:
            run.evidence["suspected_promo_spikes_uncovered"] = len(uncovered)
        use_forecast_baseline = bool(
            inputs.use_forecast and forecast.ok and forecast.baseline_daily is not None
        )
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
            daily_sales_override=forecast.baseline_daily if use_forecast_baseline else None,
        )
        run.result = calc
        run.decision_metrics = {
            "daily_avg": str(calc.daily_sales) if calc.daily_sales is not None else None,
            "daily_avg_source": "forecast_baseline" if use_forecast_baseline else "longest_window",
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
        if decision.decision == PolicyDecision.DENY:
            run.stop_code = "policy_deny"
            run.stop_message = "策略判定 deny（辅助档仅只读）：不生成采购草稿与审批单"
            steps.append(PipelineStep("create_draft", "STOPPED", run.stop_message))
            self._record_outcome(run, intent, decision, result="denied", detail={"stop_code": "policy_deny"})
            return self._finish(run, "STOPPED", steps)

        # 5) 本地采购草稿与采购单对象（草稿只落本地；写回在 resume 审批通过后）
        write_mode = getattr(self.purchase_writer, "mode", "local_stub")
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
            # 冻结字段（不随写侧开关变化）：保持 payload 哈希稳定，避免同一幂等键因开关切换
            # 触发 idempotency_conflict；实际写入模式记录在 purchase_order.write_mode 与写回回执中
            "write_side_enabled": False,
        }
        payload_hash = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        existing = self._draft_by_key(key)
        if existing is not None and existing.payload_hash == payload_hash:
            # ACC-025：同幂等键重复提交不产生副作用 —— 直接复用既有运行，不追加账本、不回退状态
            prior = self._run_by_draft(existing.receipt_id)
            if prior is not None:
                reused = replace(prior)
                reused.role = role
                reused.autonomy = str(autonomy)
                reused.steps = tuple(prior.steps)
                reused.evidence = {**prior.evidence, **dict(inputs.evidence)}
                return reused
            # 兜底：检查点缺失（如状态目录被清理）时按既有草稿与审批单状态恢复
            run.draft_receipt = existing
            approval = self._approval_by_draft.get(existing.receipt_id)
            run.approval = approval
            steps.append(PipelineStep("create_draft", "OK", f"幂等命中，复用既有草稿 {existing.receipt_id}（不重复建单）"))
            run.tracking = _tracking_for(inputs.as_of, winner.lead_days)
            return self._finish(run, _state_from_approval(approval), steps)
        try:
            receipt = self.drafts.save("purchase_order", payload, idempotency_key=key) if self.drafts else None
        except IdempotencyConflictError as exc:
            run.stop_code, run.stop_message = "idempotency_conflict", str(exc)
            steps.append(PipelineStep("create_draft", "STOPPED", str(exc)))
            self._record_outcome(run, intent, decision, result="stopped", detail={"stop_code": "idempotency_conflict"})
            return self._finish(run, "STOPPED", steps)
        run.draft_receipt = receipt
        steps.append(PipelineStep("create_draft", "OK", f"本地草稿 {receipt.receipt_id if receipt else '未配置草稿仓储'}（写回在审批后按打桩执行）"))

        # 6) 审批单创建并提交（DRAFT → PENDING）；同时建立采购订单对象（pending_approval）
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
        run.purchase_order = PurchaseOrder(
            idempotency_key=key,
            sku=inputs.sku,
            supplier_code=winner.supplier_code,
            supplier_name=winner.supplier_name,
            quantity=int(calc.suggested_qty or 0),
            unit_price=winner.price,
            cargo_value=calc.order_value if calc.order_value is not None else Decimal("0"),
            status="pending_approval",
            po_no=None,
            approval_ref=approval_id,
            currency="CNY",
            as_of=inputs.as_of,
            target_arrival_date=calc.target_arrival_date,
            write_mode=write_mode,
            write_receipt=None,
            created_at=_now_iso(),
        )
        steps.append(PipelineStep("create_approval", "PENDING", f"{approval_id} → PENDING；审批链 {required}"))

        # 7) 到货跟踪（FR-037）
        run.tracking = _tracking_for(inputs.as_of, winner.lead_days)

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
        # 深拷贝：后续变更在保存成功前不影响检查点里的既有快照（含嵌套采购单/审批单）
        return copy.deepcopy(cp.run)

    def _save(
        self, run: ReplenishmentRun, state: str, detail: str, step_name: str, *, add_step: bool = True
    ) -> ReplenishmentRun:
        run.status = state
        run.checkpoint_state = state
        if add_step:
            run.steps = (*run.steps, PipelineStep(step_name, "OK" if state != "REJECTED" else "STOPPED", detail))
        run.explanation = explain_run(run)
        self.checkpoints.save(run, state)
        self._record_run_index(run)
        return run

    def approve(self, run_id: str, *, approver: str, role: str = "approver") -> ReplenishmentRun:
        require_permission(role, "approve")
        run = self._load(run_id)
        if run.approval is None:
            raise DomainError(f"运行 {run_id} 无审批单")
        before = list(run.approval.approved_by)
        self.approvals.approve(run.approval, approver=approver)
        changed = len(run.approval.approved_by) > len(before)
        if changed:
            self._append_purchase_ledger(
                run,
                result="approved",
                actor=approver,
                approval_ref=run.approval.request_id,
                amount=run.approval.amount,
                detail={
                    "approval_state": run.approval.state.value,
                    "approved_by": list(run.approval.approved_by),
                    "required_approvers": list(run.approval.required_approvers),
                    "role": role,
                },
            )
        state = "APPROVED" if run.approval.state == ApprovalState.APPROVED else "PENDING_APPROVAL"
        if changed:
            detail = (
                f"{approver} 批准；已批准 {run.approval.approved_by}/{list(run.approval.required_approvers)}；"
                f"当前 {run.approval.state.value}"
            )
        else:
            detail = f"{approver} 重复批准（幂等，不重复计数、不重复记账）；当前 {run.approval.state.value}"
        return self._save(run, state, detail, "approve", add_step=changed)

    def reject(self, run_id: str, *, actor: str, reason: str, role: str = "approver") -> ReplenishmentRun:
        require_permission(role, "reject")
        run = self._load(run_id)
        if run.approval is None:
            raise DomainError(f"运行 {run_id} 无审批单")
        self.approvals.reject(run.approval, actor=actor, reason=reason)
        if run.purchase_order is not None and run.purchase_order.status == "pending_approval":
            run.purchase_order.status = "rejected"
            run.purchase_order.write_receipt = {
                "po_no": None,
                "status": "rejected",
                "message": f"审批驳回：{run.approval.reject_reason}",
                "mode": "approval_rejected",
                "erp_written": False,
                "written_at": _now_iso(),
            }
        self._append_purchase_ledger(
            run,
            result="rejected",
            actor=actor,
            approval_ref=run.approval.request_id,
            amount=run.approval.amount,
            detail={
                "reason": run.approval.reject_reason,
                "role": role,
                "purchase_order_status": run.purchase_order.status if run.purchase_order else None,
            },
        )
        return self._save(run, "REJECTED", f"{actor} 驳回：{reason}", "reject")

    def _build_order_from_run(self, run: ReplenishmentRun) -> PurchaseOrder:
        """旧检查点兼容：缺失采购单对象时由草稿/推荐供应商重建。"""
        payload = dict(run.draft_receipt.payload) if run.draft_receipt is not None else {}
        sup = run.supplier_selection.recommended if run.supplier_selection else None
        qty = payload.get("suggested_qty")
        qty_int: int | None
        try:
            qty_int = int(qty) if qty is not None else None
        except (TypeError, ValueError):
            qty_int = None
        return PurchaseOrder(
            idempotency_key=run.idempotency_key or "",
            sku=run.sku,
            supplier_code=str(payload.get("supplier_code") or (sup.supplier_code if sup else "")),
            supplier_name=str(payload.get("supplier_name") or (sup.supplier_name if sup else "")),
            quantity=qty_int if qty_int is not None else 0,
            unit_price=Decimal(str(payload.get("unit_price") or (sup.price if sup else "0"))),
            cargo_value=Decimal(str(payload.get("cargo_value") or "0")),
            status="pending_approval",
            po_no=None,
            approval_ref=run.approval.request_id if run.approval else None,
            currency="CNY",
            as_of=run.as_of,
            target_arrival_date=run.result.target_arrival_date if run.result else None,
            write_mode=getattr(self.purchase_writer, "mode", "local_stub"),
            created_at=_now_iso(),
        )

    def resume(
        self,
        run_id: str,
        *,
        role: str = "planner",
        check_date: date | None = None,
        purchase_writer: Any | None = None,
    ) -> ReplenishmentRun:
        """FR-035：审批通过后恢复续跑：写回（权威校验 + 回执 + PO 号）→ 审批单 EXECUTED → 到货跟踪。

        幂等（ACC-025）：已执行/已失败/已驳回的运行重复 resume 直接返回原运行，不追加账本、步骤与 PO 号。

        `purchase_writer` 用于页面级受控写侧开关：显式传入时用该写入器完成写回
        （真实 ERP 写入或本地打桩），不传则用装配时注入的默认写入器。
        """
        require_permission(role, "resume")
        writer = purchase_writer if purchase_writer is not None else self.purchase_writer
        run = self._load(run_id)
        if run.draft_receipt is None:
            raise DomainError(f"运行 {run_id} 无本地草稿，不能 resume")
        if run.approval is None:
            raise DomainError(f"运行 {run_id} 无审批单")
        if run.status in ("EXECUTED_LOCAL", "EXECUTED", "FAILED", "REJECTED"):
            return run
        if run.approval.state == ApprovalState.EXECUTED:
            if run.purchase_order is not None and run.purchase_order.po_no:
                return self._mark_executed(
                    run, order=run.purchase_order, receipt=run.purchase_order.write_receipt or {},
                    role=role, check_date=check_date, ledger_result="executed_local",
                    note="审批单已 EXECUTED，按既有 PO 同步运行态（不重复写入）",
                )
            raise DomainError(f"运行 {run_id} 审批单已执行但缺少 PO 号，状态不一致，需人工核对")
        if run.approval.state != ApprovalState.APPROVED:
            raise DomainError(f"运行 {run_id} 尚未全部批准，不能 resume")

        order = run.purchase_order
        if order is None:
            order = self._build_order_from_run(run)
            run.purchase_order = order

        # FR-028 权威校验：供应商须在 ERP 主数据内、数量须 > 0；无法校验即拒绝（fail-closed）
        master = run.evidence.get("supplier_master_codes")
        master_source = str(run.evidence.get("supplier_master_source") or "run_evidence")
        if master is None:
            if run.supplier_selection and run.supplier_selection.ranked:
                master = [s.supplier_code for s in run.supplier_selection.ranked]
                master_source = "offers_derived"
            else:
                master = None
                master_source = "unavailable"
        check = validate_purchase_order(
            supplier_code=order.supplier_code, quantity=order.quantity, supplier_master=master
        )
        run.evidence["write_authority_check"] = {**check.as_dict(), "supplier_master_source": master_source}
        if not check.ok:
            order.status = "failed"
            order.write_receipt = {
                "po_no": order.po_no,
                "status": "rejected",
                "message": check.message,
                "mode": "authority_validation",
                "erp_written": False,
                "written_at": _now_iso(),
            }
            run.stop_code = "write_rejected"
            run.stop_message = check.message
            self._append_purchase_ledger(
                run, result="failed", actor=role, approval_ref=run.approval.request_id,
                amount=order.cargo_value,
                detail={"stop_code": "write_rejected", "authority_code": check.code, "po_no": order.po_no},
            )
            return self._finish_append(
                run, "FAILED", name="write_erp", status="FAILED",
                detail=f"write_rejected: {check.message}",
            )

        with self._po_lock:
            po_no = order.po_no or self._allocate_po_no(run.as_of)
            order.write_mode = getattr(writer, "mode", "local_stub")
            try:
                receipt = writer.write(order, po_no=po_no)
            except Exception as exc:  # noqa: BLE001 - 写回异常 → FAILED 短路
                message = f"write_error: {type(exc).__name__}: {exc}"
                order.status = "failed"
                order.write_receipt = {
                    "po_no": order.po_no, "status": "failed", "message": message,
                    "mode": getattr(writer, "mode", "local_stub"),
                    "erp_written": False, "written_at": _now_iso(),
                }
                run.stop_code = "write_error"
                run.stop_message = message
                self._append_purchase_ledger(
                    run, result="failed", actor=role, approval_ref=run.approval.request_id,
                    amount=order.cargo_value,
                    detail={"stop_code": "write_error", "po_no": order.po_no},
                )
                return self._finish_append(run, "FAILED", name="write_erp", status="FAILED", detail=message)
            order.po_no = str(receipt.get("po_no") or po_no)
            order.write_receipt = dict(receipt)
            try:
                self.approvals.execute(run.approval, actor=role, execution_ref=order.po_no)
            except Exception as exc:  # noqa: BLE001 - 审批执行记录失败 → FAILED 短路
                message = f"execution_ref_failed: {type(exc).__name__}: {exc}"
                order.status = "failed"
                order.write_receipt = {**dict(receipt), "status": "failed", "message": message}
                run.stop_code = "write_error"
                run.stop_message = message
                self._append_purchase_ledger(
                    run, result="failed", actor=role, approval_ref=run.approval.request_id,
                    amount=order.cargo_value,
                    detail={"stop_code": "write_error", "po_no": order.po_no},
                )
                return self._finish_append(run, "FAILED", name="write_erp", status="FAILED", detail=message)

        order.status = "confirmed"
        run.purchase_order = order
        erp_written = bool(receipt.get("erp_written"))
        note = (
            f"审批通过后写回确认；已真实写入 ERP 采购单"
            f"（{receipt.get('external_order_sn') or order.po_no}）"
            if erp_written
            else "审批通过后写回确认；回执为本地打桩（erp_written=False），未产生真实 ERP 写入"
        )
        return self._mark_executed(
            run, order=order, receipt=receipt, role=role, check_date=check_date,
            ledger_result="executed_local",
            note=note,
        )

    def _mark_executed(
        self,
        run: ReplenishmentRun,
        *,
        order: PurchaseOrder,
        receipt: Mapping[str, Any],
        role: str,
        check_date: date | None,
        ledger_result: str,
        note: str,
    ) -> ReplenishmentRun:
        lead_days = 0
        if run.tracking and run.tracking.get("lead_days") is not None:
            lead_days = int(run.tracking["lead_days"])
        elif run.supplier_selection and run.supplier_selection.recommended is not None:
            lead_days = int(run.supplier_selection.recommended.lead_days)
        if run.approval is None:
            raise DomainError(f"运行 {run.run_id} 无审批单，无法确认执行")
        tracking = _tracking_for(run.as_of, lead_days, po_no=order.po_no, check_date=check_date)
        run.tracking = tracking
        run.approval.execution_ref = order.po_no
        run.purchase_order = order
        run.stop_code = None
        run.stop_message = None
        erp_written = bool(receipt.get("erp_written"))
        if erp_written and ledger_result == "executed_local":
            ledger_result = "executed_erp"
        if erp_written and "本地打桩" in note:
            note = (
                "审批通过后写回确认：已真实写入 ERP 采购单"
                f"（{receipt.get('external_order_sn') or order.po_no}）"
            )
        self._append_purchase_ledger(
            run,
            result=ledger_result,
            actor=role,
            approval_ref=run.approval.request_id,
            amount=order.cargo_value,
            detail={
                "po_no": order.po_no,
                "execution_ref": order.po_no,
                "write_mode": order.write_mode,
                "erp_written": bool(receipt.get("erp_written", False)),
                "purchase_order_status": order.status,
                "approval_state": run.approval.state.value,
                "draft_receipt": run.draft_receipt.receipt_id if run.draft_receipt else None,
                "note": note,
            },
        )
        steps = list(run.steps)
        steps.append(
            PipelineStep(
                "write_erp", "OK",
                f"PO {order.po_no} {order.status}（{order.write_mode}，erp_written={bool(receipt.get('erp_written'))}）；"
                + (
                    f"ERP 单据 {receipt.get('external_order_sn') or order.po_no}"
                    f"{'（幂等复用）' if receipt.get('idempotent_hit') else ''}；"
                    if receipt.get("erp_written") else ""
                )
                + f"审批单 {run.approval.state.value}",
            )
        )
        steps.append(
            PipelineStep("track_arrival", "OK", f"ETA {tracking['eta']}，状态 {tracking['state']}"),
        )
        final_status = "EXECUTED" if erp_written else "EXECUTED_LOCAL"
        return self._finish(run, final_status, steps)

    def refresh_tracking(
        self,
        run_id: str,
        *,
        check_date: date | None = None,
        erp: Any | None = None,
        role: str = "viewer",
    ) -> ReplenishmentRun:
        """FR-037 到货确认：按检查日期与 ERP 只读实绩刷新跟踪状态（scheduled / arrived）。

        - 传入 erp（ERPAdapter）时只读查询 `/purchase-orders?custom_order_sn=PO 号` 做实际到货确认；
        - 本地打桩 PO 不落 ERP，查无记录时保持 scheduled 并在 note 中标注，不编造已到。
        """
        require_permission(role, "read")
        run = self._load(run_id)
        order = run.purchase_order
        if order is None or not order.po_no:
            raise DomainError(f"运行 {run_id} 尚无已写入采购单，无法跟踪到货")
        lead_days = 0
        if run.tracking and run.tracking.get("lead_days") is not None:
            lead_days = int(run.tracking["lead_days"])
        elif run.supplier_selection and run.supplier_selection.recommended is not None:
            lead_days = int(run.supplier_selection.recommended.lead_days)
        confirmed_by: str | None = None
        note: str | None = None
        erp_status: str | None = None
        if erp is not None:
            try:
                rows = list(erp.iter_items("purchase_orders", {"custom_order_sn": order.po_no}, max_pages=1))
            except Exception as exc:  # noqa: BLE001 - 只读查询失败不改结论，只标注
                rows = []
                note = f"ERP 到货确认读取失败：{type(exc).__name__}: {exc}"
            matched = [r for r in rows if str(r.get("custom_order_sn") or "") == order.po_no]
            if matched:
                row = matched[0]
                erp_status = str(row.get("status_text") or row.get("status") or "")
                received = _as_int(row.get("received_qty"))
                arrived_text = any(k in erp_status.lower() for k in ("已完成", "已入库", "已到货", "已收货", "completed"))
                if (received is not None and received >= order.quantity) or arrived_text:
                    confirmed_by = f"erp:purchase_orders.order_sn={row.get('order_sn') or '—'}"
                elif "取消" in erp_status or "cancel" in erp_status.lower():
                    note = f"ERP 采购单状态为 {erp_status}（未到货）"
            elif note is None:
                note = "ERP /purchase-orders 未检索到该 custom_order_sn（本地打桩 PO 不落 ERP）"
        tracking = _tracking_for(
            run.as_of, lead_days, po_no=order.po_no, check_date=check_date,
            confirmed_by=confirmed_by, note=note,
        )
        if erp_status is not None:
            tracking["erp_status"] = erp_status
        run.tracking = tracking
        self._append_purchase_ledger(
            run,
            result="arrival_checked",
            actor=role,
            approval_ref=run.approval.request_id if run.approval else None,
            amount=order.cargo_value,
            detail={
                "po_no": order.po_no,
                "tracking_state": tracking["state"],
                "eta": tracking["eta"],
                "checked_at": tracking["checked_at"],
                "confirmed_by": confirmed_by,
                "erp_queried": erp is not None,
                "note": note,
            },
        )
        run.explanation = explain_run(run)
        self.checkpoints.save(run, run.status or run.checkpoint_state)
        self._record_run_index(run)
        return run
