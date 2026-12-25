"""策略与风险分级（FR-023 / FR-030 / FR-031 / FR-038 / FR-039；§9.2.4、§9.2.6）。

- 金额档位：<1 万 auto；1 万–50 万 approval；>50 万 multi_approval；
- 自治矩阵：辅助/半自动/自治 × LOW/MEDIUM/HIGH；
- 付款动作始终 deny；只读动作始终 auto；采购单（不可撤销写操作）必然走审批；
- 策略版本可登记/回滚/跨版本复算，账本记录盖章 policy_version。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping

from src.domain.money import to_decimal

IRREVERSIBLE_ACTIONS = frozenset({"purchase_order"})


class AutonomyLevel(str, Enum):
    ASSIST = "assist"          # 辅助（只读）
    SEMI = "semi"              # 半自动
    AUTONOMOUS = "autonomous"  # 自治


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RiskRoute(str, Enum):
    AUTO = "auto"
    APPROVAL = "approval"
    MULTI_APPROVAL = "multi_approval"


class ActionKind(str, Enum):
    READ = "read"
    WRITE = "write"
    PAYMENT = "payment"


class PolicyDecision(str, Enum):
    AUTO = "auto"
    APPROVAL = "approval"
    MULTI_APPROVAL = "multi_approval"
    DENY = "deny"


_RISK_BY_ROUTE: Mapping[RiskRoute, RiskLevel] = {
    RiskRoute.AUTO: RiskLevel.LOW,
    RiskRoute.APPROVAL: RiskLevel.MEDIUM,
    RiskRoute.MULTI_APPROVAL: RiskLevel.HIGH,
}

# 自治矩阵：自治档 × 风险等级 → 决策（§9.2.6）
AUTONOMY_MATRIX: Mapping[AutonomyLevel, Mapping[RiskLevel, PolicyDecision]] = {
    AutonomyLevel.ASSIST: {
        RiskLevel.LOW: PolicyDecision.DENY,
        RiskLevel.MEDIUM: PolicyDecision.DENY,
        RiskLevel.HIGH: PolicyDecision.DENY,
    },
    AutonomyLevel.SEMI: {
        RiskLevel.LOW: PolicyDecision.APPROVAL,
        RiskLevel.MEDIUM: PolicyDecision.APPROVAL,
        RiskLevel.HIGH: PolicyDecision.MULTI_APPROVAL,
    },
    AutonomyLevel.AUTONOMOUS: {
        RiskLevel.LOW: PolicyDecision.AUTO,
        RiskLevel.MEDIUM: PolicyDecision.APPROVAL,
        RiskLevel.HIGH: PolicyDecision.MULTI_APPROVAL,
    },
}


@dataclass(frozen=True)
class RiskAssessment:
    amount: Decimal
    risk_level: RiskLevel
    route: RiskRoute
    approvers: tuple[str, ...]
    policy_version: str


@dataclass(frozen=True)
class PolicyVersion:
    """一版风险阈值与审批人配置。同一金额在不同版本下可得到不同风险档。"""

    version: str
    auto_below: Decimal = field(default_factory=lambda: Decimal("10000"))
    multi_above: Decimal = field(default_factory=lambda: Decimal("500000"))
    approvers_approval: tuple[str, ...] = ("采购经理",)
    approvers_multi: tuple[str, ...] = ("采购经理", "财务", "负责人")

    def __post_init__(self) -> None:
        if not self.version:
            raise ValueError("策略版本号不能为空")
        auto_below = to_decimal(self.auto_below)
        multi_above = to_decimal(self.multi_above)
        if auto_below <= 0 or multi_above <= 0:
            raise ValueError("策略阈值必须为正数")
        if auto_below >= multi_above:
            raise ValueError("auto 阈值必须小于 multi 阈值")
        object.__setattr__(self, "auto_below", auto_below)
        object.__setattr__(self, "multi_above", multi_above)

    def classify(self, amount: object) -> RiskAssessment:
        amt = to_decimal(amount)
        if amt < 0:
            raise ValueError(f"金额不能为负: {amt}")
        if amt < self.auto_below:
            return RiskAssessment(amt, RiskLevel.LOW, RiskRoute.AUTO, (), self.version)
        if amt <= self.multi_above:
            return RiskAssessment(
                amt, RiskLevel.MEDIUM, RiskRoute.APPROVAL, tuple(self.approvers_approval), self.version
            )
        return RiskAssessment(
            amt, RiskLevel.HIGH, RiskRoute.MULTI_APPROVAL, tuple(self.approvers_multi), self.version
        )


DEFAULT_POLICY_VERSION = PolicyVersion(version="v1")


class PolicyRegistry:
    """策略版本注册表：登记 / 回滚 / 跨版本复算（FR-039）。

    可选持久化：传入 store（需实现 load_policy_state/save_policy_state）时，
    登记的版本与激活版本跨进程重启恢复；传入 ledger 时，登记与激活/回滚追加审计记录。
    """

    def __init__(
        self,
        initial: PolicyVersion | None = None,
        *,
        store: Any | None = None,
        ledger: Any | None = None,
    ) -> None:
        self._versions: dict[str, PolicyVersion] = {}
        self._active_version: str | None = None
        self._store = store
        self._ledger = ledger
        if not self._load():
            self.register(initial or DEFAULT_POLICY_VERSION, activate=True, audit=False)

    # ------------------------------------------------------------ 持久化
    def _load(self) -> bool:
        if self._store is None:
            return False
        loader = getattr(self._store, "load_policy_state", None)
        if loader is None:
            return False
        try:
            raw = loader()
        except Exception:  # noqa: BLE001 - 持久化损坏时回退默认版本，不阻断启动
            return False
        if not isinstance(raw, Mapping):
            return False
        versions = raw.get("versions")
        if not isinstance(versions, list):
            return False
        for item in versions:
            if not isinstance(item, Mapping):
                continue
            try:
                policy = PolicyVersion(
                    version=str(item.get("version") or ""),
                    auto_below=item.get("auto_below", "10000"),
                    multi_above=item.get("multi_above", "500000"),
                    approvers_approval=tuple(str(a) for a in item.get("approvers_approval") or ()),
                    approvers_multi=tuple(str(a) for a in item.get("approvers_multi") or ()),
                )
            except (ValueError, TypeError):
                continue  # 跳过损坏版本
            self._versions[policy.version] = policy
            if policy.version == raw.get("active_version"):
                self._active_version = policy.version
        if not self._versions:
            return False
        if self._active_version is None or self._active_version not in self._versions:
            self._active_version = next(iter(self._versions))
        return True

    def _persist(self) -> None:
        if self._store is None:
            return
        saver = getattr(self._store, "save_policy_state", None)
        if saver is None:
            return
        saver(
            {
                "active_version": self._active_version,
                "versions": [
                    {
                        "version": policy.version,
                        "auto_below": str(policy.auto_below),
                        "multi_above": str(policy.multi_above),
                        "approvers_approval": list(policy.approvers_approval),
                        "approvers_multi": list(policy.approvers_multi),
                    }
                    for policy in self._versions.values()
                ],
            }
        )

    def _audit(self, result: str, version: str, detail: Mapping[str, Any]) -> None:
        if self._ledger is None:
            return
        try:
            self._ledger.append(
                action_type="policy_version",
                target=version,
                risk_level="low",
                result=result,
                policy_version=version,
                actor="system",
                detail=dict(detail),
            )
        except Exception:  # noqa: BLE001 - 审计写入失败不得阻断策略变更
            pass

    # ------------------------------------------------------------ 版本操作
    def register(self, policy: PolicyVersion, *, activate: bool = False, audit: bool = True) -> None:
        if policy.version in self._versions:
            raise ValueError(f"策略版本已存在: {policy.version}")
        self._versions[policy.version] = policy
        if activate or self._active_version is None:
            self._active_version = policy.version
        self._persist()
        if audit:
            self._audit(
                "policy_registered",
                policy.version,
                {
                    "active_version": self._active_version,
                    "auto_below": str(policy.auto_below),
                    "multi_above": str(policy.multi_above),
                    "approvers_approval": list(policy.approvers_approval),
                    "approvers_multi": list(policy.approvers_multi),
                },
            )

    def get(self, version: str) -> PolicyVersion:
        try:
            return self._versions[version]
        except KeyError as exc:
            raise ValueError(f"未知策略版本: {version}") from exc

    @property
    def active_version(self) -> str:
        assert self._active_version is not None
        return self._active_version

    def active(self) -> PolicyVersion:
        return self.get(self.active_version)

    def activate(self, version: str) -> PolicyVersion:
        policy = self.get(version)
        previous = self._active_version
        self._active_version = version
        self._persist()
        self._audit("policy_activated", version, {"previous": previous, "active_version": version})
        return policy

    def rollback(self, version: str) -> PolicyVersion:
        """回滚到指定历史版本（等价于激活旧版本）。"""
        return self.activate(version)

    def versions(self) -> tuple[str, ...]:
        return tuple(self._versions)

    def classify(self, amount: object, version: str | None = None) -> RiskAssessment:
        policy = self.get(version) if version is not None else self.active()
        return policy.classify(amount)


def classify_risk(
    amount: object, policy_version: PolicyVersion | None = None, *, registry: PolicyRegistry | None = None, version: str | None = None
) -> RiskAssessment:
    """按金额档位分级；可指定单版本策略或从注册表取版本。"""
    if registry is not None:
        return registry.classify(amount, version)
    return (policy_version or DEFAULT_POLICY_VERSION).classify(amount)


@dataclass(frozen=True)
class ActionIntent:
    action_type: str
    kind: ActionKind
    amount: object = Decimal("0")
    irreversible: bool = False
    idempotency_key: str | None = None
    target: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.kind, str):
            object.__setattr__(self, "kind", ActionKind(self.kind))


@dataclass(frozen=True)
class PolicyResult:
    decision: PolicyDecision
    risk_level: RiskLevel
    risk_route: RiskRoute
    approvers: tuple[str, ...]
    policy_version: str
    reason: str


def _approvers_for(decision: PolicyDecision, assessment: RiskAssessment, policy: PolicyVersion) -> tuple[str, ...]:
    if decision == PolicyDecision.APPROVAL:
        return tuple(policy.approvers_approval)
    if decision == PolicyDecision.MULTI_APPROVAL:
        return tuple(policy.approvers_multi)
    return ()


def decide_policy(
    intent: ActionIntent,
    *,
    autonomy: AutonomyLevel | str = AutonomyLevel.SEMI,
    policy_version: PolicyVersion | None = None,
    registry: PolicyRegistry | None = None,
    version: str | None = None,
) -> PolicyResult:
    """按动作类型 + 金额风险 + 自治档判定；付款 deny、只读 auto、写操作按矩阵。"""
    if isinstance(autonomy, str):
        autonomy = AutonomyLevel(autonomy)
    policy = registry.get(version) if (registry is not None and version) else (
        registry.active() if registry is not None else (policy_version or DEFAULT_POLICY_VERSION)
    )
    assessment = policy.classify(intent.amount)

    if intent.kind == ActionKind.PAYMENT:
        return PolicyResult(
            PolicyDecision.DENY,
            assessment.risk_level,
            assessment.route,
            (),
            policy.version,
            "付款动作始终拒绝（安全底线）",
        )
    if intent.kind == ActionKind.READ:
        return PolicyResult(
            PolicyDecision.AUTO,
            assessment.risk_level,
            assessment.route,
            (),
            policy.version,
            "只读动作始终自动执行",
        )

    decision = AUTONOMY_MATRIX[autonomy][assessment.risk_level]
    reason = f"写操作按自治矩阵：{autonomy.value} × {assessment.risk_level.value} → {decision.value}"
    irreversible = intent.irreversible or intent.action_type in IRREVERSIBLE_ACTIONS
    if irreversible and decision == PolicyDecision.AUTO:
        escalated = PolicyDecision.APPROVAL
        decision = escalated
        reason = "采购单/不可撤销写操作必然走审批（由 auto 升级为 approval）"
    approvers = _approvers_for(decision, assessment, policy)
    return PolicyResult(decision, assessment.risk_level, assessment.route, approvers, policy.version, reason)
