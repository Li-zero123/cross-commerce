"""审批状态机（FR-032；§9.2.5）。

DRAFT → PENDING → APPROVED → EXECUTED；任一环节可 REJECTED。
- 未批准即执行、从非 PENDING 审批、越权审批人 → 抛异常；
- multi_approval 需全部审批链成员批准后才进入 APPROVED；
- 执行必须提供审批引用（execution_ref）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Callable

from src.domain.errors import InvalidTransitionError, PermissionDeniedError
from src.domain.money import to_decimal


class ApprovalState(str, Enum):
    DRAFT = "DRAFT"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXECUTED = "EXECUTED"


@dataclass
class ApprovalRecord:
    request_id: str
    action_type: str
    target: str
    amount: Decimal
    risk_level: str
    required_approvers: tuple[str, ...]
    policy_version: str
    state: ApprovalState = ApprovalState.DRAFT
    approved_by: list[str] = field(default_factory=list)
    rejected_by: str | None = None
    reject_reason: str | None = None
    execution_ref: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ApprovalMachine:
    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or _now

    def create_request(
        self,
        *,
        request_id: str,
        action_type: str,
        target: str,
        amount: object,
        risk_level: str,
        required_approvers: tuple[str, ...] | list[str],
        policy_version: str,
    ) -> ApprovalRecord:
        approvers = tuple(required_approvers)
        if not request_id:
            raise ValueError("request_id 不能为空")
        record = ApprovalRecord(
            request_id=request_id,
            action_type=action_type,
            target=target,
            amount=to_decimal(amount),
            risk_level=risk_level,
            required_approvers=approvers,
            policy_version=policy_version,
        )
        self._append_history(record, "create", "system", ApprovalState.DRAFT, ApprovalState.DRAFT)
        return record

    def submit(self, record: ApprovalRecord, *, actor: str) -> ApprovalRecord:
        if record.state != ApprovalState.DRAFT:
            raise InvalidTransitionError(
                f"审批单 {record.request_id} 当前为 {record.state.value}，仅 DRAFT 可提交（收到 submit by {actor}）"
            )
        self._transition(record, ApprovalState.PENDING, "submit", actor)
        return record

    def approve(self, record: ApprovalRecord, *, approver: str) -> ApprovalRecord:
        if record.state != ApprovalState.PENDING:
            raise InvalidTransitionError(
                f"审批单 {record.request_id} 当前为 {record.state.value}，仅 PENDING 可审批"
            )
        self._require_approver(record, approver)
        if approver in record.approved_by:
            return record  # 幂等：同一审批人重复批准不重复计数
        if not record.required_approvers:
            raise InvalidTransitionError("审批链为空：未配置审批人，不能批准")
        record.approved_by.append(approver)
        self._append_history(record, "approve", approver, record.state, record.state)
        if all(name in record.approved_by for name in record.required_approvers):
            self._transition(record, ApprovalState.APPROVED, "approved_all", approver)
        return record

    def reject(self, record: ApprovalRecord, *, actor: str, reason: str) -> ApprovalRecord:
        if record.state in (ApprovalState.EXECUTED, ApprovalState.REJECTED):
            raise InvalidTransitionError(
                f"审批单 {record.request_id} 当前为 {record.state.value}，不能驳回"
            )
        self._require_approver(record, actor)
        if not (reason or "").strip():
            raise ValueError("驳回必须填写原因")
        record.rejected_by = actor
        record.reject_reason = reason.strip()
        self._transition(record, ApprovalState.REJECTED, "reject", actor, detail=record.reject_reason)
        return record

    def execute(self, record: ApprovalRecord, *, actor: str, execution_ref: str) -> ApprovalRecord:
        if record.state != ApprovalState.APPROVED:
            raise InvalidTransitionError(
                f"审批单 {record.request_id} 当前为 {record.state.value}，未批准即执行被拒绝"
            )
        if not (execution_ref or "").strip():
            raise InvalidTransitionError("执行必须提供审批引用 execution_ref")
        record.execution_ref = execution_ref.strip()
        self._transition(record, ApprovalState.EXECUTED, "execute", actor, detail=record.execution_ref)
        return record

    # ------------------------------------------------------------ helpers
    def _require_approver(self, record: ApprovalRecord, actor: str) -> None:
        if actor not in record.required_approvers:
            raise PermissionDeniedError(
                f"越权审批人 '{actor}'：审批单 {record.request_id} 需要 {record.required_approvers}"
            )

    def _transition(
        self,
        record: ApprovalRecord,
        target: ApprovalState,
        action: str,
        actor: str,
        *,
        detail: str | None = None,
    ) -> None:
        self._append_history(record, action, actor, record.state, target, detail=detail)
        record.state = target

    def _append_history(
        self,
        record: ApprovalRecord,
        action: str,
        actor: str,
        from_state: ApprovalState,
        to_state: ApprovalState,
        *,
        detail: str | None = None,
    ) -> None:
        record.history.append(
            {
                "action": action,
                "actor": actor,
                "from": from_state.value,
                "to": to_state.value,
                "detail": detail,
                "at": self._clock().isoformat(timespec="seconds"),
            }
        )
