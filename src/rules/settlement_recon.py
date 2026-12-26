"""结算对账（订单毛额 vs ERP 应收 due_amount；FR-048~051）。

口径来源：`docs/03_profit_recon_erp_mapping.md` §三/§4.4 与规格 §8.3.7~8.3.11。

- 匹配键：订单号 + 交易类型（sale）+ 币种 + 周期（订单归属月）；应收接口无期间字段，
  周期按订单归属月归属，属于接口限制，须在结果中标注（不能独立验证跨期）；
- 预期 expected = `sales-orders.economics.gross_cents`（毛额）；实际 actual = `accounts-receivable.due_amount`（毛应收）；
- 差异 diff = expected − actual：正 = 应收少记（需核查），负 = 应收多记（需核查），0 = 对平；
- 差异分类 category：对平 → confirmed；有差异 → hypothesis（原因未证实；不认定平台收费错误、不据此断定买家少付）；
- 退款单（refund_cents > 0 或状态已退款）从主对账分流，单独列「退款单核对」（含退货单 refund_view 与 AR 参照）；
- 缺 economics 的订单不计算预期（不以顶层 amount 替代），列「待补明细」；
- 一单多条应收 → row_inflated（先逐条核对，不直接相减认定差异）；币种不一致 / due 缺失 / 查询失败 → 单独列示待核对；
- 收款核验：recorded_paid / reversed_amount / balance 缺失保留 None 并标「待核实」；evidence_status=mismatch 保留待核实，
  即使金额对平也不认定已收款；本模块只核对订单金额与应收记录，不是银行到账核对。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from src.domain.money import quantize_cent
from src.rules.finance_profit import optional_decimal
from src.rules.invoice_matching import InvoiceCheckRow, match_order_invoices

_ZERO = Decimal("0")
_CENTS = Decimal("100")
_MATCH_KEY_SEP = "|"


# ------------------------------------------------------------------ 应收记录
@dataclass(frozen=True)
class ReceivableRecord:
    record_id: str
    order_sn: str
    currency: str
    ordered_amount: Decimal | None
    due_amount: Decimal | None
    recorded_paid: Decimal | None
    reversed_amount: Decimal | None
    balance: Decimal | None
    evidence_status: str | None
    voucher_ids: tuple[str, ...]
    order_status: str | None
    counterparty: str | None
    source_resource: str | None


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def receivable_from_erp(raw: Mapping[str, Any]) -> ReceivableRecord:
    vouchers = raw.get("voucher_ids")
    if isinstance(vouchers, (list, tuple)):
        voucher_ids = tuple(str(v) for v in vouchers if v is not None)
    elif vouchers in (None, ""):
        voucher_ids = ()
    else:
        voucher_ids = (str(vouchers),)
    rid = raw.get("id")
    return ReceivableRecord(
        record_id=str(rid) if rid is not None else "",
        order_sn=str(raw.get("order_sn") or ""),
        currency=(str(raw.get("currency") or "").strip().upper() or "UNKNOWN"),
        ordered_amount=optional_decimal(raw.get("ordered_amount")),
        due_amount=optional_decimal(raw.get("due_amount")),
        recorded_paid=optional_decimal(raw.get("recorded_paid")),
        reversed_amount=optional_decimal(raw.get("reversed_amount")),
        balance=optional_decimal(raw.get("balance")),
        evidence_status=_text(raw.get("evidence_status")),
        voucher_ids=voucher_ids,
        order_status=_text(raw.get("order_status")),
        counterparty=_text(raw.get("counterparty")),
        source_resource=_text(raw.get("source_resource")),
    )


def _as_record(value: ReceivableRecord | Mapping[str, Any]) -> ReceivableRecord:
    return value if isinstance(value, ReceivableRecord) else receivable_from_erp(value)


# ------------------------------------------------------------------ 行与结果结构
@dataclass(frozen=True)
class SettlementExpectation:
    order_sn: str
    transaction_type: str  # "sale"
    currency: str
    period: str
    amount: Decimal
    order_status: str | None
    payment_status: str | None
    refund_status: str | None
    order_time: str | None


@dataclass(frozen=True)
class SettlementRow:
    order_sn: str
    transaction_type: str
    currency: str
    period: str
    match_key: str
    classification: str  # matched | difference | missing_actual | missing_expected | row_inflated | currency_mismatch | pending_actual_amount | pending_evidence
    category: str  # confirmed | hypothesis | pending
    expected_amount: Decimal | None
    actual_amount: Decimal | None
    diff: Decimal | None
    diff_direction: str  # 对平 / 应收少记 / 应收多记 / —
    exposure_amount: Decimal | None
    actual_row_count: int
    actual_record_ids: tuple[str, ...]
    actual_due_amounts: tuple[Decimal | None, ...]
    voucher_ids: tuple[str, ...]
    evidence_status: str | None
    verification: str
    verification_note: str
    recorded_paid: Decimal | None
    reversed_amount: Decimal | None
    balance: Decimal | None
    order_status: str | None
    payment_status: str | None
    refund_status: str | None
    hypothesis: str
    next_step: str
    actionability: int
    note: str | None = None


@dataclass(frozen=True)
class UnpricedOrder:
    order_sn: str
    order_id: str | None
    currency: str
    order_status: str | None
    payment_status: str | None
    reason: str
    ar_due_amount: Decimal | None
    ar_record_ids: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class RefundCheckRow:
    order_sn: str
    currency: str
    refund_amount: Decimal | None
    gross: Decimal | None
    fee: Decimal | None
    settlement: Decimal | None
    order_status: str | None
    refund_status: str | None
    ar_due_amount: Decimal | None
    ar_recorded_paid: Decimal | None
    ar_reversed_amount: Decimal | None
    ar_balance: Decimal | None
    ar_evidence_status: str | None
    ar_record_ids: tuple[str, ...]
    return_count: int
    return_no: str | None
    return_state: str | None
    return_refund_amount: Decimal | None
    refund_view_actual: Decimal | None
    refund_view_evidence: str | None
    check_status: str  # matched | difference | pending_evidence
    note: str


@dataclass(frozen=True)
class SettlementReconResult:
    total_orders: int
    sale_expectations: int
    refund_orders: int
    unpriced_orders: int
    compared_orders: int
    amount_matched: int
    amount_matched_evidence_verified: int
    differences: tuple[SettlementRow, ...]
    matched_rows: tuple[SettlementRow, ...]
    unmatched_expected: tuple[SettlementRow, ...]
    unmatched_actual: tuple[SettlementRow, ...]
    row_inflated: tuple[SettlementRow, ...]
    currency_mismatch: tuple[SettlementRow, ...]
    pending_evidence: tuple[SettlementRow, ...]
    refund_checks: tuple[RefundCheckRow, ...]
    unpriced: tuple[UnpricedOrder, ...]
    exposure_by_currency: dict[str, Decimal]
    evidence_status_counts: dict[str, int]
    notes: tuple[str, ...]
    invoice_checks: tuple[InvoiceCheckRow, ...] = ()


_ACTIONABILITY: dict[str, int] = {
    "matched": 0,
    "pending_actual_amount": 1,
    "pending_evidence": 1,
    "missing_actual": 2,
    "missing_expected": 2,
    "row_inflated": 3,
    "currency_mismatch": 3,
    "difference": 3,
}

_NOTES: tuple[str, ...] = (
    "匹配键：订单号 + 交易类型 + 币种 + 周期；应收接口不含期间字段，周期按订单归属月归属（无法独立验证跨期），此为接口限制。",
    "口径：预期 = 订单 economics.gross_cents（毛额），实际 = 应收 due_amount（毛应收）；差异 = 预期 − 实际；正 = 应收少记（需核查），负 = 应收多记（需核查）。",
    "退款单（refund_cents > 0 或已退款）从主对账分流，单独核对；平台费/退款不进入主对账差异。",
    "本对账只核对订单金额与应收记录，不是银行到账核对；金额对平不等于客户已付款或资金已到账。",
    "收款/冲销/余额缺失保留 None 并标「待核实」，不按 0；evidence_status=mismatch 保留待核实，不因金额相符认定已收款。",
    "差异分类为 hypothesis（原因未证实）：不认定平台收费错误，不据此断定买家少付或平台少结算；需按下一步取证并在财务确认后形成结论。",
    "缺 economics 的订单不计算预期（不以顶层 amount 替代），列入待补明细。",
)


# ------------------------------------------------------------------ 辅助
def _period_of(order_time: object) -> str:
    text = str(order_time or "").strip()
    match = re.match(r"^(\d{4})-(\d{2})", text)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return "unknown"


def _match_key(order_sn: str, transaction_type: str, currency: str, period: str) -> str:
    return _MATCH_KEY_SEP.join((order_sn, transaction_type, currency, period))


def _parse_order_economics(order: Mapping[str, Any]) -> tuple[Decimal, Decimal] | None:
    econ = order.get("economics")
    if not isinstance(econ, Mapping):
        return None
    raw_gross = econ.get("gross_cents")
    raw_refund = econ.get("refund_cents")
    if raw_gross is None or raw_refund is None:
        return None
    try:
        gross_dec = Decimal(str(raw_gross).strip())
        refund_dec = Decimal(str(raw_refund).strip())
        if gross_dec != gross_dec.to_integral_value() or refund_dec != refund_dec.to_integral_value():
            return None
    except Exception:  # noqa: BLE001 - 非法数值按缺经济学快照处理
        return None
    return (gross_dec / _CENTS).quantize(Decimal("0.01")), (refund_dec / _CENTS).quantize(Decimal("0.01"))


def _is_refund_order(order: Mapping[str, Any], refund: Decimal) -> bool:
    status_text = str(order.get("status_text") or "")
    refund_status = str(order.get("refund_status") or "")
    return refund > 0 or "退款" in status_text or "退款" in refund_status


def assess_payment(record: ReceivableRecord) -> tuple[str, str]:
    """应收记录的收款核验标签与说明（不把金额相符当作已收款）。"""
    ev = (record.evidence_status or "").strip().lower()
    parts: list[str] = []
    if ev == "verified":
        if record.recorded_paid is None or record.balance is None:
            label = "待核实"
            parts.append(
                "evidence_status=verified，但应收接口未返回已收金额或余额"
                f"（recorded_paid={'缺失' if record.recorded_paid is None else record.recorded_paid}，"
                f"balance={'缺失' if record.balance is None else record.balance}），不能确认已收款"
            )
        elif record.balance > 0:
            label = "存在未结余额"
            parts.append(f"应收记录余额 {record.balance}（应收侧未结清，不等于银行未到账）")
        else:
            label = "已结清（记录口径）"
            parts.append("应收记录显示已结清（balance=0）；仍需凭证判断收款/冲销，不等于银行到账")
        parts.append(f"evidence_status={record.evidence_status}")
    elif ev in {"mismatch", "legacy_unverified"}:
        label = "待核实"
        parts.append(
            f"evidence_status={record.evidence_status}：核验未通过/历史未核验，保留待核实；金额相符也不能认定已收款或已完成结算"
        )
    elif not ev:
        label = "待核实"
        parts.append("evidence_status 缺失：核验状态未知，保留待核实")
    else:
        label = "待核实"
        parts.append(f"evidence_status={record.evidence_status}：未识别核验状态，保留待核实")
    if record.recorded_paid is not None:
        parts.append(f"已收金额(记录) {record.recorded_paid}")
    if record.reversed_amount is not None and record.reversed_amount > 0:
        parts.append(f"含冲销 {record.reversed_amount}（冲销≠退款）")
    return label, "；".join(parts)


def _dir_label(diff: Decimal | None) -> str:
    if diff is None:
        return "—"
    if diff > 0:
        return "应收少记"
    if diff < 0:
        return "应收多记"
    return "对平"


def _row_sort_key(row: SettlementRow) -> tuple[Decimal, int, str]:
    magnitude = abs(row.diff) if row.diff is not None else abs(row.exposure_amount or _ZERO)
    return (-magnitude, -row.actionability, row.order_sn)


# ------------------------------------------------------------------ 主对账
def reconcile_settlement(
    orders: Sequence[Mapping[str, Any]],
    receivables_by_order: Mapping[str, Sequence[ReceivableRecord | Mapping[str, Any]]],
    *,
    extra_receivables: Sequence[ReceivableRecord | Mapping[str, Any]] = (),
    receivable_errors: Mapping[str, str] | None = None,
    returns_by_order_id: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    invoices_by_order_id: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    invoice_errors: Mapping[str, str] | None = None,
) -> SettlementReconResult:
    """结算对账主入口（纯规则，无副作用）。"""
    errors = dict(receivable_errors or {})
    returns = returns_by_order_id or {}

    sale_map: dict[str, SettlementExpectation] = {}
    sale_dupes: dict[str, int] = {}
    refund_infos: list[dict[str, Any]] = []
    unpriced_raw: list[tuple[Mapping[str, Any], str]] = []
    order_id_by_sn: dict[str, str] = {}

    for order in orders:
        sn = str(order.get("order_sn") or "").strip()
        if not sn:
            continue
        if order.get("id") is not None:
            order_id_by_sn[sn] = str(order.get("id"))
        parsed = _parse_order_economics(order)
        if parsed is None:
            has_econ = isinstance(order.get("economics"), Mapping)
            reason = "economics 字段缺失/非整分（gross_cents、refund_cents 不可用）" if has_econ else "缺 economics 经济快照（无 gross_cents）"
            unpriced_raw.append((order, reason))
            continue
        gross, refund = parsed
        currency = (str(order.get("currency") or "UNKNOWN").strip().upper() or "UNKNOWN")
        if _is_refund_order(order, refund):
            refund_infos.append({"order": order, "gross": gross, "refund": refund, "currency": currency})
            continue
        period = _period_of(order.get("order_time"))
        expectation = SettlementExpectation(
            order_sn=sn,
            transaction_type="sale",
            currency=currency,
            period=period,
            amount=gross,
            order_status=_text(order.get("status_text")),
            payment_status=_text(order.get("payment_status")),
            refund_status=_text(order.get("refund_status")),
            order_time=_text(order.get("order_time")),
        )
        key = _match_key(sn, "sale", currency, period)
        existing = sale_map.get(key)
        if existing is None:
            sale_map[key] = expectation
        else:
            sale_map[key] = SettlementExpectation(
                order_sn=existing.order_sn,
                transaction_type=existing.transaction_type,
                currency=existing.currency,
                period=existing.period,
                amount=quantize_cent(existing.amount + expectation.amount),
                order_status=existing.order_status,
                payment_status=existing.payment_status,
                refund_status=existing.refund_status,
                order_time=existing.order_time,
            )
            sale_dupes[key] = sale_dupes.get(key, 1) + 1

    normalized: dict[str, list[ReceivableRecord]] = {}
    for sn, records in (receivables_by_order or {}).items():
        normalized[str(sn)] = [_as_record(r) for r in records or ()]
    extra_records = [_as_record(r) for r in extra_receivables or ()]

    matched_rows: list[SettlementRow] = []
    differences: list[SettlementRow] = []
    unmatched_expected: list[SettlementRow] = []
    currency_mismatch: list[SettlementRow] = []
    row_inflated: list[SettlementRow] = []
    pending: list[SettlementRow] = []

    main_sns = set(sale_map.keys())

    for key, exp in sale_map.items():
        sn = exp.order_sn
        key_text = _match_key(sn, exp.transaction_type, exp.currency, exp.period)
        recs = normalized.get(sn, [])
        common = {
            "order_sn": sn,
            "transaction_type": exp.transaction_type,
            "currency": exp.currency,
            "period": exp.period,
            "match_key": key_text,
            "order_status": exp.order_status,
            "payment_status": exp.payment_status,
            "refund_status": exp.refund_status,
        }
        dup_note = f"订单行重复 {sale_dupes[key]} 条，已按匹配键汇总" if key in sale_dupes else None

        if sn in errors:
            pending.append(
                SettlementRow(
                    **common,
                    classification="pending_evidence", category="pending",
                    expected_amount=exp.amount, actual_amount=None, diff=None, diff_direction="—",
                    exposure_amount=exp.amount, actual_row_count=0, actual_record_ids=(),
                    actual_due_amounts=(), voucher_ids=(), evidence_status=None,
                    verification="待核实", verification_note=f"应收查询失败，未能完成核对：{errors[sn]}",
                    recorded_paid=None, reversed_amount=None, balance=None,
                    hypothesis="应收查询失败，无法确认是否存在应收记录（不代表缺失）",
                    next_step="重试 /accounts-receivable?order_sn=… 或人工在 ERP 查询该单应收记录后再对账",
                    actionability=_ACTIONABILITY["pending_evidence"], note=dup_note,
                )
            )
            continue

        if not recs:
            unmatched_expected.append(
                SettlementRow(
                    **common,
                    classification="missing_actual", category="hypothesis",
                    expected_amount=exp.amount, actual_amount=None, diff=None, diff_direction="—",
                    exposure_amount=exp.amount, actual_row_count=0, actual_record_ids=(),
                    actual_due_amounts=(), voucher_ids=(), evidence_status=None,
                    verification="—", verification_note="无应收记录，无法核验收款/余额",
                    recorded_paid=None, reversed_amount=None, balance=None,
                    hypothesis="有预期无结算：应收侧未找到匹配记录（待验证：跨期记账、单号映射错误或财务记录缺失）；不认定平台漏记或买家未付",
                    next_step="核对 ERP 应收明细与财务凭证，确认是否漏记、跨期或单号不一致；必要时按原单号补查",
                    actionability=_ACTIONABILITY["missing_actual"], note=dup_note,
                )
            )
            continue

        matching = [r for r in recs if r.currency == exp.currency]
        others = [r for r in recs if r.currency != exp.currency]
        if not matching:
            currency_mismatch.append(
                SettlementRow(
                    **common,
                    classification="currency_mismatch", category="hypothesis",
                    expected_amount=exp.amount,
                    actual_amount=sum((r.due_amount or _ZERO for r in others), _ZERO) if any(r.due_amount is not None for r in others) else None,
                    diff=None, diff_direction="—",
                    exposure_amount=exp.amount, actual_row_count=len(others),
                    actual_record_ids=tuple(r.record_id for r in others),
                    actual_due_amounts=tuple(r.due_amount for r in others),
                    voucher_ids=tuple(v for r in others for v in r.voucher_ids),
                    evidence_status=others[0].evidence_status if others else None,
                    verification="待核实", verification_note="币种不一致，未做金额比较",
                    recorded_paid=others[0].recorded_paid if others else None,
                    reversed_amount=others[0].reversed_amount if others else None,
                    balance=others[0].balance if others else None,
                    hypothesis=(
                        f"币种不一致：订单 {exp.currency} / 应收 {', '.join(sorted({r.currency for r in others}))}"
                        "（待验证：币种口径不一致或录入错误）；不认定平台多记或少记"
                    ),
                    next_step="核对订单与应收币种配置；修正币种后重新对账，勿直接比较不同币种金额",
                    actionability=_ACTIONABILITY["currency_mismatch"], note=dup_note,
                )
            )
            continue

        if len(matching) > 1:
            all_due_known = all(r.due_amount is not None for r in matching)
            actual = quantize_cent(sum((r.due_amount for r in matching if r.due_amount is not None), _ZERO)) if all_due_known else None
            diff = quantize_cent(exp.amount - actual) if actual is not None else None
            row_inflated.append(
                SettlementRow(
                    **common,
                    classification="row_inflated", category="hypothesis",
                    expected_amount=exp.amount, actual_amount=actual, diff=diff, diff_direction=_dir_label(diff),
                    exposure_amount=abs(diff) if diff is not None else exp.amount,
                    actual_row_count=len(matching),
                    actual_record_ids=tuple(r.record_id for r in matching),
                    actual_due_amounts=tuple(r.due_amount for r in matching),
                    voucher_ids=tuple(v for r in matching for v in r.voucher_ids),
                    evidence_status=matching[0].evidence_status,
                    verification="待核实", verification_note="一单多条应收记录：逐条核对后再确认金额与收款",
                    recorded_paid=None, reversed_amount=None, balance=None,
                    hypothesis="一单多条应收记录（重复记账 / 拆分记账 / 红冲）：不直接以合计差额认定少记或多记",
                    next_step="逐条核对应收记录 ID 与凭证，确认重复、拆分或冲销关系后再复核金额",
                    actionability=_ACTIONABILITY["row_inflated"], note=dup_note,
                )
            )
            continue

        rec = matching[0]
        verification, verification_note = assess_payment(rec)
        row_common = {
            **common,
            "actual_row_count": 1,
            "actual_record_ids": (rec.record_id,),
            "actual_due_amounts": (rec.due_amount,),
            "voucher_ids": rec.voucher_ids,
            "evidence_status": rec.evidence_status,
            "verification": verification,
            "verification_note": verification_note,
            "recorded_paid": rec.recorded_paid,
            "reversed_amount": rec.reversed_amount,
            "balance": rec.balance,
        }
        if rec.due_amount is None:
            pending.append(
                SettlementRow(
                    **row_common,
                    classification="pending_actual_amount", category="pending",
                    expected_amount=exp.amount, actual_amount=None, diff=None, diff_direction="—",
                    exposure_amount=exp.amount,
                    hypothesis="应收记录 due_amount 缺失，无法比较预期与实际",
                    next_step="补齐应收金额或调取原始应收凭证后再对账",
                    actionability=_ACTIONABILITY["pending_actual_amount"], note=dup_note,
                )
            )
            continue

        actual = rec.due_amount
        diff = quantize_cent(exp.amount - actual)
        if diff == 0:
            matched_rows.append(
                SettlementRow(
                    **row_common,
                    classification="matched", category="confirmed",
                    expected_amount=exp.amount, actual_amount=actual, diff=diff, diff_direction="对平",
                    exposure_amount=None,
                    hypothesis="金额对平（gross = due_amount）；收款状态以应收记录 evidence_status 与凭证为准，金额对平不等于已收款",
                    next_step="金额已对平；如需确认收款，核对 recorded_paid / 收款凭证 / 银行流水（本模块不做银行到账核对）",
                    actionability=_ACTIONABILITY["matched"], note=dup_note,
                )
            )
        else:
            direction = _dir_label(diff)
            differences.append(
                SettlementRow(
                    **row_common,
                    classification="difference", category="hypothesis",
                    expected_amount=exp.amount, actual_amount=actual, diff=diff, diff_direction=direction,
                    exposure_amount=abs(diff),
                    hypothesis=(
                        f"{direction}（预期 {exp.amount} − 实际 {actual} = {diff}）：原因待验证（可能为优惠口径、应收记账差异、"
                        "跨期或数据同步差异）；不认定平台收费错误，不据此断定买家少付或平台少结算"
                    ),
                    next_step=(
                        "按原单号 + 应收记录 ID + 凭证 ID 回溯结算明细，核对 gross_cents 与 due_amount 的差异来源（优惠/调整/同步/凭证）"
                    ),
                    actionability=_ACTIONABILITY["difference"], note=dup_note,
                )
            )

    # 额外提供的应收记录（有结算无预期）：排除已出现在订单集合中的单号
    known_sns = {e.order_sn for e in sale_map.values()}
    known_sns |= {str(info["order"].get("order_sn") or "") for info in refund_infos}
    known_sns |= {str(order.get("order_sn") or "") for order, _ in unpriced_raw}
    extras_grouped: dict[str, list[ReceivableRecord]] = {}
    for rec in extra_records:
        if not rec.order_sn or rec.order_sn in known_sns:
            continue
        extras_grouped.setdefault(rec.order_sn, []).append(rec)
    unmatched_actual: list[SettlementRow] = []
    for sn, recs in sorted(extras_grouped.items()):
        due_known = all(r.due_amount is not None for r in recs)
        actual = quantize_cent(sum((r.due_amount for r in recs if r.due_amount is not None), _ZERO)) if due_known else None
        currency = recs[0].currency
        inflated = len(recs) > 1
        unmatched_actual.append(
            SettlementRow(
                order_sn=sn,
                transaction_type="sale",
                currency=currency,
                period="unknown",
                match_key=_match_key(sn, "sale", currency, "unknown"),
                classification="row_inflated" if inflated else "missing_expected",
                category="hypothesis",
                expected_amount=None,
                actual_amount=actual,
                diff=None,
                diff_direction="—",
                exposure_amount=actual,
                actual_row_count=len(recs),
                actual_record_ids=tuple(r.record_id for r in recs),
                actual_due_amounts=tuple(r.due_amount for r in recs),
                voucher_ids=tuple(v for r in recs for v in r.voucher_ids),
                evidence_status=recs[0].evidence_status,
                verification=assess_payment(recs[0])[0],
                verification_note=assess_payment(recs[0])[1],
                recorded_paid=recs[0].recorded_paid,
                reversed_amount=recs[0].reversed_amount,
                balance=recs[0].balance,
                order_status=recs[0].order_status,
                payment_status=None,
                refund_status=None,
                hypothesis=(
                    "有结算无预期：应收/结算侧有记录，但订单预期侧无对应订单（待验证：平台费用补扣或调账、跨期结算、"
                    "数据同步遗漏或映射错误、其他业务收入或扣款）；不强行匹配到某一订单，不认定平台多记"
                ),
                next_step=(
                    "先看该记录类型：费用补扣/调账 → 费用类核查；跨期 → 确认所属账期后归位；数据缺失 → 补录或修正映射关系；"
                    "保留原记录 ID 与凭证备查"
                ),
                actionability=_ACTIONABILITY["missing_expected"],
                note="应收记录无订单期间字段，period 记为 unknown" + ("；一单多条应收记录，逐条核对" if inflated else ""),
            )
        )

    # 待补明细（缺 economics，无法计算预期）
    unpriced: list[UnpricedOrder] = []
    for order, reason in unpriced_raw:
        sn = str(order.get("order_sn") or "").strip()
        recs = normalized.get(sn, [])
        due_known = all(r.due_amount is not None for r in recs) if recs else False
        ar_due = quantize_cent(sum((r.due_amount for r in recs if r.due_amount is not None), _ZERO)) if due_known else None
        unpriced.append(
            UnpricedOrder(
                order_sn=sn,
                order_id=str(order.get("id")) if order.get("id") is not None else None,
                currency=(str(order.get("currency") or "UNKNOWN").strip().upper() or "UNKNOWN"),
                order_status=_text(order.get("status_text")),
                payment_status=_text(order.get("payment_status")),
                reason=reason,
                ar_due_amount=ar_due,
                ar_record_ids=tuple(r.record_id for r in recs),
                note=(
                    "缺经济快照：不以顶层 amount 代替 gross_cents 计算预期，不参与主对账差异；"
                    "应收记录仅作参照，需补齐 economics 后重算（FR-047 / ACC-041）"
                ),
            )
        )

    # 退款单核对（分流）
    refund_checks: list[RefundCheckRow] = []
    for info in refund_infos:
        order = info["order"]
        sn = str(order.get("order_sn") or "").strip()
        currency = info["currency"]
        recs = normalized.get(sn, [])
        primary = recs[0] if recs else None
        order_id = order.get("id")
        ret_items = list(returns.get(str(order_id), []) or []) if order_id is not None else []
        ret = next((r for r in ret_items if isinstance(r, Mapping) and isinstance(r.get("refund_view"), Mapping)), None)
        if ret is None and ret_items:
            ret = ret_items[0] if isinstance(ret_items[0], Mapping) else None
        return_no = _text(ret.get("return_no")) if ret else None
        return_state = _text(ret.get("state")) if ret else None
        return_refund_amount = optional_decimal(ret.get("refund_amount")) if ret else None
        refund_view_actual: Decimal | None = None
        refund_view_evidence: str | None = None
        if ret is not None and isinstance(ret.get("refund_view"), Mapping):
            rv = ret["refund_view"]
            actual_node = rv.get("actual")
            if isinstance(actual_node, Mapping):
                refund_view_actual = optional_decimal(actual_node.get("amount"))
            refund_view_evidence = _text(rv.get("evidence_status"))
        actual_refund = refund_view_actual if refund_view_actual is not None else return_refund_amount
        refund_amount = info["refund"]
        if actual_refund is None:
            check_status = "pending_evidence"
            note = (
                "未取到退货单/退款凭证的实际退款金额：仅列示订单 economics.refund_cents，不视为已核对；"
                "需补退货单或退款凭证；退款不自动冲回已核定商品成本，成本回转需检验/库存处置记录（FR-052）"
            )
        elif actual_refund == refund_amount:
            check_status = "matched"
            note = (
                "退货单实际退款与订单 economics.refund_cents 一致（仅核对退款记录）；"
                "退款单已从主对账分流；成本回转需检验/库存处置证据，不自动冲回（FR-052）"
            )
        else:
            check_status = "difference"
            note = (
                f"退货单实退 {actual_refund} ≠ 订单退款 {refund_amount}：待核对（不自动认定平台/买家责任）；"
                "退款不自动冲回已核定商品成本（FR-052）"
            )
        if primary is not None:
            note += f"；应收记录按毛应收列示（due={primary.due_amount}），不进入主对账差异，冲销/退款凭证需单独核对"
            if primary.reversed_amount is not None and primary.reversed_amount > 0:
                note += f"；应收含冲销 {primary.reversed_amount}（冲销≠退款）"
        econ = order.get("economics") if isinstance(order.get("economics"), Mapping) else {}
        econ_fee = optional_decimal(econ.get("fee_cents"))
        econ_settlement = optional_decimal(econ.get("settlement_cents"))
        refund_checks.append(
            RefundCheckRow(
                order_sn=sn,
                currency=currency,
                refund_amount=refund_amount,
                gross=info["gross"],
                fee=quantize_cent(econ_fee / _CENTS) if econ_fee is not None else None,
                settlement=quantize_cent(econ_settlement / _CENTS) if econ_settlement is not None else None,
                order_status=_text(order.get("status_text")),
                refund_status=_text(order.get("refund_status")),
                ar_due_amount=primary.due_amount if primary else None,
                ar_recorded_paid=primary.recorded_paid if primary else None,
                ar_reversed_amount=primary.reversed_amount if primary else None,
                ar_balance=primary.balance if primary else None,
                ar_evidence_status=primary.evidence_status if primary else None,
                ar_record_ids=tuple(r.record_id for r in recs),
                return_count=len(ret_items),
                return_no=return_no,
                return_state=return_state,
                return_refund_amount=return_refund_amount,
                refund_view_actual=refund_view_actual,
                refund_view_evidence=refund_view_evidence,
                check_status=check_status,
                note=note,
            )
        )

    # 排序与聚合
    differences_sorted = tuple(sorted(differences, key=_row_sort_key))
    matched_sorted = tuple(sorted(matched_rows, key=lambda r: r.order_sn))
    unmatched_sorted = tuple(sorted(unmatched_expected, key=_row_sort_key))
    unmatched_actual_sorted = tuple(sorted(unmatched_actual, key=_row_sort_key))
    inflated_sorted = tuple(sorted(row_inflated, key=_row_sort_key))
    currency_sorted = tuple(sorted(currency_mismatch, key=_row_sort_key))
    pending_sorted = tuple(sorted(pending, key=_row_sort_key))

    all_rows: list[SettlementRow] = [
        *matched_sorted, *differences_sorted, *unmatched_sorted, *unmatched_actual_sorted,
        *inflated_sorted, *currency_sorted, *pending_sorted,
    ]
    exposure_by_currency: dict[str, Decimal] = {}
    for row in all_rows:
        if row.exposure_amount is None:
            continue
        exposure_by_currency[row.currency] = quantize_cent(
            exposure_by_currency.get(row.currency, _ZERO) + row.exposure_amount
        )

    ev_counts: dict[str, int] = {}
    for recs in normalized.values():
        for rec in recs:
            key = rec.evidence_status or "missing"
            ev_counts[key] = ev_counts.get(key, 0) + 1
    for row in unmatched_actual_sorted:
        key = row.evidence_status or "missing"
        ev_counts[key] = ev_counts.get(key, 0) + 1

    matched_verified = sum(1 for r in matched_sorted if (r.evidence_status or "").lower() == "verified")
    compared = (
        len(matched_sorted) + len(differences_sorted) + len(unmatched_sorted)
        + len(inflated_sorted) + len(currency_sorted) + len(pending_sorted)
    )

    invoice_checks = match_order_invoices(
        orders, invoices_by_order_id, invoice_errors=invoice_errors
    )
    notes: list[str] = list(_NOTES)
    if invoice_checks:
        notes.append(
            f"商业发票逐单匹配 {len(invoice_checks)} 单（按 source_resource=sales-orders + source_id 查询）："
            "仅 confirmed 发票作为有效佐证，draft/void 不计有效；发票一致不等于已收款或平台已结算，"
            "发票未登记也不据此认定违规。"
        )
    if unpriced:
        notes.append(f"缺经济快照订单 {len(unpriced)} 单：未计算预期（不以 amount 代替），见待补明细。")
    if inflated_sorted:
        notes.append(f"一单多条应收记录 {len(inflated_sorted)} 单：已单独列示，不直接按合计差额认定差异。")
    if receivable_errors:
        notes.append(f"应收查询失败 {len(errors)} 单：列「待补证据」，不视为无应收记录。")
    if sale_dupes:
        notes.append(f"订单侧重复行 {len(sale_dupes)} 组：已按匹配键汇总并标注。")

    return SettlementReconResult(
        total_orders=len(orders),
        sale_expectations=len(sale_map),
        refund_orders=len(refund_infos),
        unpriced_orders=len(unpriced),
        compared_orders=compared,
        amount_matched=len(matched_sorted),
        amount_matched_evidence_verified=matched_verified,
        differences=differences_sorted,
        matched_rows=matched_sorted,
        unmatched_expected=unmatched_sorted,
        unmatched_actual=unmatched_actual_sorted,
        row_inflated=inflated_sorted,
        currency_mismatch=currency_sorted,
        pending_evidence=pending_sorted,
        refund_checks=tuple(refund_checks),
        unpriced=tuple(unpriced),
        exposure_by_currency=exposure_by_currency,
        evidence_status_counts=ev_counts,
        notes=tuple(notes),
        invoice_checks=invoice_checks,
    )


__all__ = [
    "InvoiceCheckRow",
    "ReceivableRecord",
    "RefundCheckRow",
    "SettlementExpectation",
    "SettlementReconResult",
    "SettlementRow",
    "UnpricedOrder",
    "assess_payment",
    "receivable_from_erp",
    "reconcile_settlement",
]
