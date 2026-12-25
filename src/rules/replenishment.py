"""自动补货确定性计算与停止条件（FR-019 / FR-020 / FR-021 / FR-023；§9.2.1、§9.2.3、§9.2.4）。

公式：
- 日均销量 = 最长销售窗口的净销量 ÷ 窗口天数（窗口须已剔除取消与活动峰值）；
- 目标库存 = 日均销量 ×（交期 + 安全天数）；
- 净缺口 = max(0, 目标库存 − 现存 − FBA − 有效在途)；
- 建议补货量 = ceil(max(净缺口, MOQ) ÷ 箱规) × 箱规。

停止原因代码（遇阻即停，不擅自减量）：
规格明文 6 类：missing_sales / negative_inventory / invalid_carton / budget_conflict /
idempotency_conflict / no_compliant_supplier（后两类分别在下方与 suppliers 模块）。
另有两类数据完整性守卫：missing_inventory（库存字段缺失，不臆造 0）、invalid_rule（交期/安全天数/MOQ/单位成本缺失或非法）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING
from typing import Sequence

from src.control.policy import DEFAULT_POLICY_VERSION, PolicyVersion, RiskLevel, RiskRoute, classify_risk
from src.domain.money import quantize_cent, to_decimal

STOP_CODES = (
    "missing_sales",
    "negative_inventory",
    "invalid_carton",
    "budget_conflict",
    "idempotency_conflict",
    "no_compliant_supplier",
    "missing_inventory",
    "invalid_rule",
)

_STOP_MESSAGES = {
    "missing_sales": "销量缺失：无法计算日均销量，停止补货计算",
    "negative_inventory": "库存为负：库存数据异常，停止补货计算",
    "invalid_carton": "箱规非法：箱规缺失或 ≤ 0，无法按箱规取整",
    "budget_conflict": "货值超预算：不擅自减量，停止并转人工",
    "idempotency_conflict": "同幂等键换数量：已有草稿数量不一致，停止",
    "no_compliant_supplier": "无合规供应商：合规过滤后无候选供应商，停止",
    "missing_inventory": "库存缺失：现存/FBA 字段缺失，不臆造为 0",
    "invalid_rule": "补货规则不完整或非法：交期/安全天数/MOQ/单位成本缺失或非法",
}


@dataclass(frozen=True)
class SalesWindow:
    days: int
    net_units: int | Decimal | None


@dataclass(frozen=True)
class InTransitShipment:
    shipment_no: str
    quantity: int
    status: str
    expected_available_date: date | str | datetime | None


@dataclass(frozen=True)
class ReplenishmentResult:
    status: str  # "OK" | "STOPPED"
    stop_code: str | None
    stop_message: str | None
    as_of: date
    target_arrival_date: date | None
    daily_sales: Decimal | None
    target_stock: Decimal | None
    on_hand: Decimal | None
    fba: Decimal | None
    effective_in_transit: int | None
    net_gap: Decimal | None
    suggested_qty: int | None
    moq: int | None
    carton_qty: int | None
    unit_cost: Decimal | None
    order_value: Decimal | None
    budget_limit: Decimal | None
    approval_route: str | None
    risk_level: str | None
    approvers: tuple[str, ...]
    policy_version: str | None

    @property
    def stopped(self) -> bool:
        return self.status == "STOPPED"


def _coerce_date(value: date | str | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def compute_daily_sales(windows: Sequence[SalesWindow]) -> Decimal | None:
    """取最长窗口的净销量 ÷ 窗口天数；销量缺失返回 None。"""
    if not windows:
        return None
    for window in windows:
        if int(window.days) <= 0:
            raise ValueError(f"销售窗口天数必须为正: {window.days!r}")
    longest = max(windows, key=lambda w: int(w.days))
    if longest.net_units is None:
        return None
    return to_decimal(longest.net_units) / Decimal(int(longest.days))


def effective_in_transit(
    shipments: Sequence[InTransitShipment], target_arrival_date: date | str
) -> int:
    """有效在途：按货件号去重；仅 confirmed；预计可售日 ≤ 目标到仓日。"""
    target = _coerce_date(target_arrival_date)
    seen: set[str] = set()
    total = 0
    for shipment in shipments:
        number = (shipment.shipment_no or "").strip()
        if not number or number in seen:
            continue
        seen.add(number)  # 同一货件号仅以首次出现为准（去重）
        if (shipment.status or "").strip() != "confirmed":
            continue
        if shipment.expected_available_date is None:
            continue  # 无法证明不晚于目标到仓日 → 不抵扣
        try:
            available = _coerce_date(shipment.expected_available_date)
        except (TypeError, ValueError):
            continue
        if available > target:
            continue
        qty = int(shipment.quantity)
        if qty > 0:
            total += qty
    return total


def _stop(
    code: str,
    *,
    as_of: date,
    **values: object,
) -> ReplenishmentResult:
    fields: dict[str, object] = {
        "as_of": as_of,
        "target_arrival_date": None,
        "daily_sales": None,
        "target_stock": None,
        "on_hand": None,
        "fba": None,
        "effective_in_transit": None,
        "net_gap": None,
        "suggested_qty": None,
        "moq": None,
        "carton_qty": None,
        "unit_cost": None,
        "order_value": None,
        "budget_limit": None,
        "approval_route": None,
        "risk_level": None,
        "approvers": (),
        "policy_version": None,
    }
    fields.update(values)
    return ReplenishmentResult(
        status="STOPPED",
        stop_code=code,
        stop_message=_STOP_MESSAGES.get(code, code),
        **fields,  # type: ignore[arg-type]
    )


def compute_replenishment(
    *,
    as_of: date | str,
    sales_windows: Sequence[SalesWindow] | None,
    on_hand: int | Decimal | None,
    fba: int | Decimal | None,
    shipments: Sequence[InTransitShipment] | None = None,
    lead_days: int | None,
    safety_days: int | None,
    moq: int | None,
    carton_qty: int | None,
    unit_cost: int | Decimal | None,
    budget_limit: int | Decimal | None = None,
    idempotency_key: str | None = None,
    existing_draft_qty: int | None = None,
    policy_version: PolicyVersion | None = None,
    daily_sales_override: int | Decimal | None = None,
) -> ReplenishmentResult:
    """确定性补货计算。任何停止条件命中即返回 STOPPED（不减少建议量凑预算）。

    daily_sales_override：可选的显式日均销量覆盖（如销量预测基线，由调用方显式开启）；
    为 None 时严格按 §9.2.1「最长窗口净销量 ÷ 窗口天数」。
    """
    as_of_date = _coerce_date(as_of)
    policy = policy_version or DEFAULT_POLICY_VERSION
    common: dict[str, object] = {"policy_version": policy.version}

    # 1) 销量缺失
    daily = compute_daily_sales(sales_windows or [])
    if daily is None:
        return _stop("missing_sales", as_of=as_of_date)
    if daily_sales_override is not None:
        daily = to_decimal(daily_sales_override)
        if daily < 0:
            return _stop("invalid_rule", as_of=as_of_date)
    common["daily_sales"] = daily

    # 2) 规则完整性（交期/安全天数/MOQ/单位成本）
    try:
        lead = int(lead_days) if lead_days is not None and not isinstance(lead_days, bool) else None
        safety = int(safety_days) if safety_days is not None and not isinstance(safety_days, bool) else None
        moq_int = int(moq) if moq is not None and not isinstance(moq, bool) else None
        cost = to_decimal(unit_cost) if unit_cost is not None else None
    except (TypeError, ValueError):
        lead = safety = moq_int = cost = None
    if (
        lead is None
        or safety is None
        or lead < 0
        or safety < 0
        or moq_int is None
        or moq_int <= 0
        or cost is None
        or cost < 0
    ):
        return _stop("invalid_rule", as_of=as_of_date, **common)

    # 3) 箱规（先判缺失/非数字 → invalid_carton）
    carton: int | None = None
    if carton_qty is not None and not isinstance(carton_qty, bool):
        try:
            carton = int(carton_qty)
        except (TypeError, ValueError):
            carton = None
    if carton is None or carton <= 0:
        return _stop("invalid_carton", as_of=as_of_date, **common, moq=moq_int, carton_qty=carton, unit_cost=cost)

    # 4) 库存：缺失 → missing_inventory；负数 → negative_inventory
    if on_hand is None or fba is None:
        return _stop("missing_inventory", as_of=as_of_date, **common, moq=moq_int, carton_qty=carton, unit_cost=cost)
    try:
        on_hand_dec = to_decimal(on_hand)
        fba_dec = to_decimal(fba)
    except ValueError:
        return _stop("missing_inventory", as_of=as_of_date, **common, moq=moq_int, carton_qty=carton, unit_cost=cost)
    if on_hand_dec < 0 or fba_dec < 0:
        return _stop(
            "negative_inventory",
            as_of=as_of_date,
            **common,
            on_hand=on_hand_dec,
            fba=fba_dec,
            moq=moq_int,
            carton_qty=carton,
            unit_cost=cost,
        )

    # 5) 确定性计算
    target_arrival = as_of_date + timedelta(days=lead)
    in_transit = effective_in_transit(shipments or [], target_arrival)
    target_stock = daily * Decimal(lead + safety)
    net_gap = max(Decimal("0"), target_stock - on_hand_dec - fba_dec - Decimal(in_transit))
    step = max(net_gap, Decimal(moq_int))
    cartons = int((step / Decimal(carton)).to_integral_value(rounding=ROUND_CEILING))
    suggested = cartons * carton
    order_value = quantize_cent(Decimal(suggested) * cost)
    budget_dec = to_decimal(budget_limit) if budget_limit is not None else None

    computed: dict[str, object] = {
        **common,
        "target_arrival_date": target_arrival,
        "target_stock": target_stock,
        "on_hand": on_hand_dec,
        "fba": fba_dec,
        "effective_in_transit": in_transit,
        "net_gap": net_gap,
        "suggested_qty": suggested,
        "moq": moq_int,
        "carton_qty": carton,
        "unit_cost": cost,
        "order_value": order_value,
        "budget_limit": budget_dec,
    }

    # 6) 幂等冲突：同一幂等键换数量 → 停止
    if idempotency_key and existing_draft_qty is not None and int(existing_draft_qty) != suggested:
        return _stop("idempotency_conflict", as_of=as_of_date, **computed)

    # 7) 预算冲突：货值超预算 → 停止（不擅自减量）
    if budget_dec is not None and order_value > budget_dec:
        return _stop("budget_conflict", as_of=as_of_date, **computed)

    # 8) 审批路由标注（金额档位 + 策略版本）
    assessment = classify_risk(order_value, policy_version=policy)
    return ReplenishmentResult(
        status="OK",
        stop_code=None,
        stop_message=None,
        as_of=as_of_date,
        approval_route=assessment.route.value,
        risk_level=assessment.risk_level.value,
        approvers=assessment.approvers,
        **computed,  # type: ignore[arg-type]
    )


__all__ = [
    "STOP_CODES",
    "InTransitShipment",
    "ReplenishmentResult",
    "RiskLevel",
    "RiskRoute",
    "SalesWindow",
    "compute_daily_sales",
    "compute_replenishment",
    "effective_in_transit",
]
