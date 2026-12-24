"""动作账本与审计看板（FR-033 / FR-040；§9.2.7）。

每条记录包含：动作类型、对象、风险等级、结果、审批引用、幂等键、策略版本、时间戳。
时间过滤仅作用于带 created_at 的记录（全部记录均由账本盖章时间）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping

from src.control.policy import ActionIntent, PolicyResult


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class LedgerRecord:
    record_id: str
    action_type: str
    target: str
    risk_level: str
    result: str
    approval_ref: str | None
    idempotency_key: str | None
    policy_version: str
    created_at: datetime
    actor: str | None = None
    amount: Decimal | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "action_type": self.action_type,
            "target": self.target,
            "risk_level": self.risk_level,
            "result": self.result,
            "approval_ref": self.approval_ref,
            "idempotency_key": self.idempotency_key,
            "policy_version": self.policy_version,
            "created_at": self.created_at.isoformat(timespec="seconds"),
            "actor": self.actor,
            "amount": str(self.amount) if self.amount is not None else None,
            "detail": dict(self.detail),
        }


class ActionLedger:
    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or _utc_now
        self._records: list[LedgerRecord] = []
        self._seq = 0

    def append(
        self,
        *,
        action_type: str,
        target: str,
        risk_level: str,
        result: str,
        policy_version: str,
        approval_ref: str | None = None,
        idempotency_key: str | None = None,
        actor: str | None = None,
        amount: Decimal | None = None,
        detail: Mapping[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> LedgerRecord:
        self._seq += 1
        record = LedgerRecord(
            record_id=f"LED-{self._seq:06d}",
            action_type=action_type,
            target=target,
            risk_level=risk_level,
            result=result,
            approval_ref=approval_ref,
            idempotency_key=idempotency_key,
            policy_version=policy_version,
            created_at=created_at or self._clock(),
            actor=actor,
            amount=amount,
            detail=dict(detail or {}),
        )
        self._records.append(record)
        return record

    def record_policy_outcome(
        self,
        intent: ActionIntent,
        decision: PolicyResult,
        *,
        result: str,
        actor: str | None = None,
        approval_ref: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> LedgerRecord:
        """把一次策略判定落账：强制盖章 policy_version 与风险等级。"""
        return self.append(
            action_type=intent.action_type,
            target=intent.target,
            risk_level=decision.risk_level.value,
            result=result,
            approval_ref=approval_ref,
            idempotency_key=intent.idempotency_key,
            policy_version=decision.policy_version,
            actor=actor,
            amount=decision_amount(intent),
            detail={**(detail or {}), "decision": decision.decision.value, "reason": decision.reason},
        )

    def list_records(
        self,
        *,
        action_type: str | None = None,
        risk_level: str | None = None,
        result: str | None = None,
        target: str | None = None,
        policy_version: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> list[LedgerRecord]:
        out: list[LedgerRecord] = []
        for rec in self._records:
            if action_type is not None and rec.action_type != action_type:
                continue
            if risk_level is not None and rec.risk_level != risk_level:
                continue
            if result is not None and rec.result != result:
                continue
            if target is not None and rec.target != target:
                continue
            if policy_version is not None and rec.policy_version != policy_version:
                continue
            if created_from is not None and rec.created_at < created_from:
                continue
            if created_to is not None and rec.created_at > created_to:
                continue
            out.append(rec)
        return out

    def aggregate(
        self,
        *,
        action_type: str | None = None,
        risk_level: str | None = None,
        result: str | None = None,
        target: str | None = None,
        policy_version: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> dict[str, Any]:
        """多维过滤 + 按结果/风险等级计数（FR-040）。"""
        records = self.list_records(
            action_type=action_type,
            risk_level=risk_level,
            result=result,
            target=target,
            policy_version=policy_version,
            created_from=created_from,
            created_to=created_to,
        )
        by_result: dict[str, int] = {}
        by_risk: dict[str, int] = {}
        for rec in records:
            by_result[rec.result] = by_result.get(rec.result, 0) + 1
            by_risk[rec.risk_level] = by_risk.get(rec.risk_level, 0) + 1
        return {"total": len(records), "by_result": by_result, "by_risk": by_risk}

    def all_records(self) -> list[LedgerRecord]:
        return list(self._records)

    def __len__(self) -> int:
        return len(self._records)


def decision_amount(intent: ActionIntent) -> Decimal | None:
    try:
        return intent.amount if isinstance(intent.amount, Decimal) else Decimal(str(intent.amount))
    except Exception:  # noqa: BLE001 - 账本不应因金额格式阻塞
        return None
