"""补货运行态 JSON 编解码（检查点持久化用）。

只做结构转换，不改任何数字或结论：Decimal→字符串、date→ISO 字符串、Enum→value；
解码时缺失字段按 None/空元组处理，损坏的检查点由调用方跳过。
"""
from __future__ import annotations

from datetime import date
from typing import Any, Mapping

from src.control.approvals import ApprovalRecord, ApprovalState
from src.control.policy import PolicyDecision, PolicyResult, RiskLevel, RiskRoute
from src.domain.money import to_decimal
from src.domain.models import DraftReceipt, PurchaseOrder
from src.rules.forecast import forecast_from_dict, forecast_to_dict
from src.rules.replenishment import ReplenishmentResult
from src.rules.suppliers import SupplierScore, SupplierSelection


def _s(value: Any) -> str | None:
    return None if value is None else str(value)


def _dec(value: Any) -> Any:
    return None if value in (None, "") else to_decimal(value)


def _date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    return date.fromisoformat(str(value)[:10])


def _int(value: Any) -> int | None:
    return None if value in (None, "") else int(value)


# ------------------------------------------------------------------ 补货计算结
def encode_result(result: ReplenishmentResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "status": result.status,
        "stop_code": result.stop_code,
        "stop_message": result.stop_message,
        "as_of": result.as_of.isoformat(),
        "target_arrival_date": result.target_arrival_date.isoformat() if result.target_arrival_date else None,
        "daily_sales": _s(result.daily_sales),
        "target_stock": _s(result.target_stock),
        "on_hand": _s(result.on_hand),
        "fba": _s(result.fba),
        "effective_in_transit": result.effective_in_transit,
        "net_gap": _s(result.net_gap),
        "suggested_qty": result.suggested_qty,
        "moq": result.moq,
        "carton_qty": result.carton_qty,
        "unit_cost": _s(result.unit_cost),
        "order_value": _s(result.order_value),
        "budget_limit": _s(result.budget_limit),
        "approval_route": result.approval_route,
        "risk_level": result.risk_level,
        "approvers": list(result.approvers),
        "policy_version": result.policy_version,
    }


def decode_result(data: Mapping[str, Any] | None) -> ReplenishmentResult | None:
    if not data:
        return None
    return ReplenishmentResult(
        status=str(data.get("status") or ""),
        stop_code=data.get("stop_code"),
        stop_message=data.get("stop_message"),
        as_of=_date(data.get("as_of")) or date.today(),
        target_arrival_date=_date(data.get("target_arrival_date")),
        daily_sales=_dec(data.get("daily_sales")),
        target_stock=_dec(data.get("target_stock")),
        on_hand=_dec(data.get("on_hand")),
        fba=_dec(data.get("fba")),
        effective_in_transit=_int(data.get("effective_in_transit")),
        net_gap=_dec(data.get("net_gap")),
        suggested_qty=_int(data.get("suggested_qty")),
        moq=_int(data.get("moq")),
        carton_qty=_int(data.get("carton_qty")),
        unit_cost=_dec(data.get("unit_cost")),
        order_value=_dec(data.get("order_value")),
        budget_limit=_dec(data.get("budget_limit")),
        approval_route=data.get("approval_route"),
        risk_level=data.get("risk_level"),
        approvers=tuple(data.get("approvers") or ()),
        policy_version=data.get("policy_version"),
    )


# ------------------------------------------------------------------ 供应商评分
def _encode_score(score: SupplierScore) -> dict[str, Any]:
    return {
        "supplier_code": score.supplier_code,
        "supplier_name": score.supplier_name,
        "price": _s(score.price),
        "lead_days": score.lead_days,
        "moq": score.moq,
        "quality_note": score.quality_note,
        "price_score": _s(score.price_score),
        "lead_score": _s(score.lead_score),
        "quality_score": _s(score.quality_score),
        "moq_score": _s(score.moq_score),
        "composite_score": _s(score.composite_score),
        "rank": score.rank,
    }


def _decode_score(data: Mapping[str, Any]) -> SupplierScore:
    return SupplierScore(
        supplier_code=str(data.get("supplier_code") or ""),
        supplier_name=str(data.get("supplier_name") or ""),
        price=_dec(data.get("price")) or to_decimal(0),
        lead_days=int(data.get("lead_days") or 0),
        moq=int(data.get("moq") or 0),
        quality_note=data.get("quality_note"),
        price_score=_dec(data.get("price_score")) or to_decimal(0),
        lead_score=_dec(data.get("lead_score")) or to_decimal(0),
        quality_score=_dec(data.get("quality_score")) or to_decimal(0),
        moq_score=_dec(data.get("moq_score")) or to_decimal(0),
        composite_score=_dec(data.get("composite_score")) or to_decimal(0),
        rank=int(data.get("rank") or 0),
    )


def encode_selection(selection: SupplierSelection | None) -> dict[str, Any] | None:
    if selection is None:
        return None
    return {
        "status": selection.status,
        "stop_code": selection.stop_code,
        "stop_message": selection.stop_message,
        "recommended": _encode_score(selection.recommended) if selection.recommended else None,
        "ranked": [_encode_score(s) for s in selection.ranked],
        "reasons": list(selection.reasons),
        "excluded_non_compliant": list(selection.excluded_non_compliant),
    }


def decode_selection(data: Mapping[str, Any] | None) -> SupplierSelection | None:
    if not data:
        return None
    recommended = data.get("recommended")
    return SupplierSelection(
        status=str(data.get("status") or ""),
        stop_code=data.get("stop_code"),
        stop_message=data.get("stop_message"),
        recommended=_decode_score(recommended) if isinstance(recommended, Mapping) else None,
        ranked=tuple(_decode_score(s) for s in data.get("ranked") or [] if isinstance(s, Mapping)),
        reasons=tuple(str(r) for r in data.get("reasons") or []),
        excluded_non_compliant=tuple(str(x) for x in data.get("excluded_non_compliant") or []),
    )


# ------------------------------------------------------------------ 控制面结果
def encode_policy(result: PolicyResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "decision": result.decision.value,
        "risk_level": result.risk_level.value,
        "risk_route": result.risk_route.value,
        "approvers": list(result.approvers),
        "policy_version": result.policy_version,
        "reason": result.reason,
    }


def decode_policy(data: Mapping[str, Any] | None) -> PolicyResult | None:
    if not data:
        return None
    return PolicyResult(
        decision=PolicyDecision(str(data.get("decision") or "deny")),
        risk_level=RiskLevel(str(data.get("risk_level") or "low")),
        risk_route=RiskRoute(str(data.get("risk_route") or "auto")),
        approvers=tuple(str(a) for a in data.get("approvers") or ()),
        policy_version=str(data.get("policy_version") or ""),
        reason=str(data.get("reason") or ""),
    )


# ------------------------------------------------------------------ 草稿与审批
def encode_draft(receipt: DraftReceipt | None) -> dict[str, Any] | None:
    if receipt is None:
        return None
    return {
        "receipt_id": receipt.receipt_id,
        "kind": receipt.kind,
        "status": receipt.status,
        "idempotency_key": receipt.idempotency_key,
        "payload_hash": receipt.payload_hash,
        "payload": dict(receipt.payload),
        "created_at": receipt.created_at,
    }


def decode_draft(data: Mapping[str, Any] | None) -> DraftReceipt | None:
    if not data:
        return None
    return DraftReceipt(
        receipt_id=str(data.get("receipt_id") or ""),
        kind=str(data.get("kind") or ""),
        status=str(data.get("status") or "DRAFT"),
        idempotency_key=data.get("idempotency_key"),
        payload_hash=str(data.get("payload_hash") or ""),
        payload=dict(data.get("payload") or {}),
        created_at=str(data.get("created_at") or ""),
    )


def encode_approval(record: ApprovalRecord | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {
        "request_id": record.request_id,
        "action_type": record.action_type,
        "target": record.target,
        "amount": _s(record.amount),
        "risk_level": record.risk_level,
        "required_approvers": list(record.required_approvers),
        "policy_version": record.policy_version,
        "state": record.state.value,
        "approved_by": list(record.approved_by),
        "rejected_by": record.rejected_by,
        "reject_reason": record.reject_reason,
        "execution_ref": record.execution_ref,
        "history": [dict(h) for h in record.history],
    }


def decode_approval(data: Mapping[str, Any] | None) -> ApprovalRecord | None:
    if not data:
        return None
    return ApprovalRecord(
        request_id=str(data.get("request_id") or ""),
        action_type=str(data.get("action_type") or ""),
        target=str(data.get("target") or ""),
        amount=_dec(data.get("amount")) or to_decimal(0),
        risk_level=str(data.get("risk_level") or ""),
        required_approvers=tuple(str(a) for a in data.get("required_approvers") or ()),
        policy_version=str(data.get("policy_version") or ""),
        state=ApprovalState(str(data.get("state") or "DRAFT")),
        approved_by=[str(a) for a in data.get("approved_by") or []],
        rejected_by=data.get("rejected_by"),
        reject_reason=data.get("reject_reason"),
        execution_ref=data.get("execution_ref"),
        history=[dict(h) for h in data.get("history") or [] if isinstance(h, Mapping)],
    )


# ------------------------------------------------------------------ 采购单
def encode_purchase_order(order: PurchaseOrder | None) -> dict[str, Any] | None:
    if order is None:
        return None
    return {
        "idempotency_key": order.idempotency_key,
        "sku": order.sku,
        "supplier_code": order.supplier_code,
        "supplier_name": order.supplier_name,
        "quantity": order.quantity,
        "unit_price": _s(order.unit_price),
        "cargo_value": _s(order.cargo_value),
        "status": order.status,
        "po_no": order.po_no,
        "approval_ref": order.approval_ref,
        "currency": order.currency,
        "as_of": order.as_of.isoformat() if order.as_of else None,
        "target_arrival_date": order.target_arrival_date.isoformat() if order.target_arrival_date else None,
        "write_mode": order.write_mode,
        "write_receipt": dict(order.write_receipt) if order.write_receipt else None,
        "created_at": order.created_at,
    }


def decode_purchase_order(data: Mapping[str, Any] | None) -> PurchaseOrder | None:
    if not isinstance(data, Mapping):
        return None
    status = str(data.get("status") or "pending_approval")
    if status not in {"pending_approval", "confirmed", "rejected", "failed"}:
        status = "failed"
    return PurchaseOrder(
        idempotency_key=str(data.get("idempotency_key") or ""),
        sku=str(data.get("sku") or ""),
        supplier_code=str(data.get("supplier_code") or ""),
        supplier_name=str(data.get("supplier_name") or ""),
        quantity=int(data.get("quantity") or 0),
        unit_price=_dec(data.get("unit_price")) or to_decimal(0),
        cargo_value=_dec(data.get("cargo_value")) or to_decimal(0),
        status=status,
        po_no=data.get("po_no"),
        approval_ref=data.get("approval_ref"),
        currency=str(data.get("currency") or "CNY"),
        as_of=_date(data.get("as_of")),
        target_arrival_date=_date(data.get("target_arrival_date")),
        write_mode=str(data.get("write_mode") or "local_stub"),
        write_receipt=dict(data["write_receipt"]) if isinstance(data.get("write_receipt"), Mapping) else None,
        created_at=str(data.get("created_at") or ""),
    )


# ------------------------------------------------------------------ 运行态
def encode_run(run: Any) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "sku": run.sku,
        "as_of": run.as_of.isoformat() if run.as_of else None,
        "source": run.source,
        "status": run.status,
        "stop_code": run.stop_code,
        "stop_message": run.stop_message,
        "decision_metrics": dict(run.decision_metrics),
        "inventory_facts": dict(run.inventory_facts),
        "result": encode_result(run.result),
        "forecast": forecast_to_dict(run.forecast) if run.forecast is not None else None,
        "supplier_selection": encode_selection(run.supplier_selection),
        "policy_result": encode_policy(run.policy_result),
        "draft_receipt": encode_draft(run.draft_receipt),
        "approval": encode_approval(run.approval),
        "purchase_order": encode_purchase_order(getattr(run, "purchase_order", None)),
        "tracking": dict(run.tracking) if run.tracking else None,
        "steps": [{"name": s.name, "status": s.status, "detail": s.detail} for s in run.steps],
        "explanation": run.explanation,
        "ledger_records": [dict(r) for r in run.ledger_records],
        "checkpoint_state": run.checkpoint_state,
        "evidence": dict(run.evidence),
        "idempotency_key": run.idempotency_key,
        "role": run.role,
        "autonomy": run.autonomy,
    }


def decode_run(data: Mapping[str, Any]) -> Any:
    from src.agents.replenishment import PipelineStep, ReplenishmentRun

    steps = tuple(
        PipelineStep(name=str(s.get("name") or ""), status=str(s.get("status") or ""), detail=str(s.get("detail") or ""))
        for s in data.get("steps") or []
        if isinstance(s, Mapping)
    )
    forecast_raw = data.get("forecast")
    return ReplenishmentRun(
        run_id=str(data.get("run_id") or ""),
        sku=str(data.get("sku") or ""),
        as_of=_date(data.get("as_of")) or date.today(),
        source=str(data.get("source") or ""),
        status=str(data.get("status") or ""),
        stop_code=data.get("stop_code"),
        stop_message=data.get("stop_message"),
        decision_metrics=dict(data.get("decision_metrics") or {}),
        inventory_facts=dict(data.get("inventory_facts") or {}),
        result=decode_result(data.get("result")),
        forecast=forecast_from_dict(forecast_raw) if isinstance(forecast_raw, Mapping) else None,
        supplier_selection=decode_selection(data.get("supplier_selection")),
        policy_result=decode_policy(data.get("policy_result")),
        draft_receipt=decode_draft(data.get("draft_receipt")),
        approval=decode_approval(data.get("approval")),
        purchase_order=decode_purchase_order(data.get("purchase_order")),
        tracking=dict(data["tracking"]) if isinstance(data.get("tracking"), Mapping) else None,
        steps=steps,
        explanation=str(data.get("explanation") or ""),
        ledger_records=tuple(dict(r) for r in data.get("ledger_records") or [] if isinstance(r, Mapping)),
        checkpoint_state=str(data.get("checkpoint_state") or ""),
        evidence=dict(data.get("evidence") or {}),
        idempotency_key=data.get("idempotency_key"),
        role=str(data.get("role") or "planner"),
        autonomy=str(data.get("autonomy") or "semi"),
    )


__all__ = [
    "decode_approval",
    "decode_draft",
    "decode_policy",
    "decode_purchase_order",
    "decode_result",
    "decode_run",
    "decode_selection",
    "encode_approval",
    "encode_draft",
    "encode_policy",
    "encode_purchase_order",
    "encode_result",
    "encode_run",
    "encode_selection",
]
