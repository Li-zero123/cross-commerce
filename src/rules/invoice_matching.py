"""商业发票逐单匹配（FR-048 辅助佐证；只读取证，不认账、不改变结算）。

数据源：`GET /api/v1/commercial-invoices?source_resource=sales-orders&source_id=<订单ID>`
（OpenAPI v5.1.0；2026-12-26 实测可用）。

口径与边界：
- 仅对销售订单（source_resource=sales-orders）按订单 ID 查询，记录其商业发票；
- 有效发票 = `status == "confirmed"`；`draft` 未确认、`void` 已作废均不作为有效结算/开票凭证；
- 预期金额 = 订单 `economics.gross_cents`（毛额，与结算对账一致）；比较 `currency` 与 `amount`；
- 一个原单至多一张未作废发票（接口约束）；若出现多张 confirmed，仅列示不合并，标待核对；
- 发票一致只代表「登记发票与订单毛额币种一致」，不代表已收款、平台已结算或银行到账；
- 缺 `economics` 的订单无法比较金额，标 `unpriced_order`；查询失败标 `pending_evidence`，
  不视为「未登记发票」；未查到发票时标 `missing` 并提示不据此认定违规。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from src.domain.money import quantize_cent
from src.rules.finance_profit import optional_decimal

_CENTS = Decimal("100")

INVOICE_CHECK_LABELS: dict[str, str] = {
    "matched": "已确认发票一致",
    "amount_difference": "发票金额差异",
    "currency_mismatch": "发票币种不一致",
    "multiple_confirmed": "多张已确认发票（待核对）",
    "draft_only": "仅有草稿发票（未确认）",
    "voided_only": "仅有作废发票",
    "missing": "未登记发票",
    "unpriced_order": "缺 economics 无法核对",
    "pending_evidence": "发票查询失败（待补证据）",
}


@dataclass(frozen=True)
class InvoiceCheckRow:
    order_sn: str
    order_id: str | None
    order_currency: str
    order_gross: Decimal | None
    invoice_count: int
    confirmed_count: int
    draft_count: int
    void_count: int
    invoice_ids: tuple[str, ...]
    invoice_nos: tuple[str, ...]
    invoice_statuses: tuple[str, ...]
    invoice_amounts: tuple[Decimal | None, ...]
    invoice_currencies: tuple[str, ...]
    valid_invoice_no: str | None
    valid_invoice_amount: Decimal | None
    valid_invoice_currency: str | None
    diff: Decimal | None  # 订单毛额 − 有效发票金额（正 = 发票少于订单毛额）
    check_status: str
    category: str  # confirmed | hypothesis | pending
    note: str


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _order_gross(order: Mapping[str, Any]) -> Decimal | None:
    econ = order.get("economics")
    if not isinstance(econ, Mapping):
        return None
    raw = econ.get("gross_cents")
    if raw is None:
        return None
    try:
        cents = Decimal(str(raw).strip())
    except Exception:  # noqa: BLE001 - 非法数值按缺 economics 处理
        return None
    if cents != cents.to_integral_value():
        return None
    return quantize_cent(cents / _CENTS)


def _invoice_status(value: Any) -> str:
    return (str(value or "").strip().lower()) or "unknown"


def match_order_invoices(
    orders: Sequence[Mapping[str, Any]],
    invoices_by_order_id: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    *,
    invoice_errors: Mapping[str, str] | None = None,
) -> tuple[InvoiceCheckRow, ...]:
    """逐单匹配商业发票（纯规则，无副作用）；按订单顺序返回。"""
    invoices = invoices_by_order_id or {}
    errors = invoice_errors or {}
    rows: list[InvoiceCheckRow] = []
    for order in orders:
        sn = str(order.get("order_sn") or "").strip()
        if not sn:
            continue
        oid = str(order.get("id")) if order.get("id") is not None else None
        currency = (str(order.get("currency") or "UNKNOWN").strip().upper() or "UNKNOWN")
        gross = _order_gross(order)

        if oid is not None and oid in errors:
            rows.append(
                InvoiceCheckRow(
                    order_sn=sn, order_id=oid, order_currency=currency, order_gross=gross,
                    invoice_count=0, confirmed_count=0, draft_count=0, void_count=0,
                    invoice_ids=(), invoice_nos=(), invoice_statuses=(), invoice_amounts=(),
                    invoice_currencies=(), valid_invoice_no=None, valid_invoice_amount=None,
                    valid_invoice_currency=None, diff=None, check_status="pending_evidence",
                    category="pending",
                    note=f"发票查询失败，未能核对该单发票（不代表未登记）：{errors[oid]}",
                )
            )
            continue

        recs = list(invoices.get(oid, ())) if oid is not None else []
        invoice_ids = tuple(str(i.get("id")) for i in recs if i.get("id") is not None)
        invoice_nos = tuple(str(i.get("invoice_no") or "") for i in recs)
        statuses = tuple(_invoice_status(i.get("status")) for i in recs)
        amounts = tuple(optional_decimal(i.get("amount")) for i in recs)
        currencies = tuple(
            (str(i.get("currency") or "").strip().upper() or "UNKNOWN") for i in recs
        )
        confirmed = [
            (i, idx) for idx, i in enumerate(recs) if statuses[idx] == "confirmed"
        ]
        drafts = [idx for idx, s in enumerate(statuses) if s == "draft"]
        voids = [idx for idx, s in enumerate(statuses) if s == "void"]
        base = dict(
            order_sn=sn, order_id=oid, order_currency=currency, order_gross=gross,
            invoice_count=len(recs), confirmed_count=len(confirmed),
            draft_count=len(drafts), void_count=len(voids),
            invoice_ids=invoice_ids, invoice_nos=invoice_nos, invoice_statuses=statuses,
            invoice_amounts=amounts, invoice_currencies=currencies,
        )

        if not recs:
            if gross is None:
                rows.append(InvoiceCheckRow(
                    **base, valid_invoice_no=None, valid_invoice_amount=None,
                    valid_invoice_currency=None, diff=None, check_status="unpriced_order",
                    category="pending",
                    note="缺 economics 经济快照，无法核对发票金额；该订单也未查到已登记发票（不以订单 amount 代替）",
                ))
            else:
                rows.append(InvoiceCheckRow(
                    **base, valid_invoice_no=None, valid_invoice_amount=None,
                    valid_invoice_currency=None, diff=None, check_status="missing",
                    category="hypothesis",
                    note="未查到该订单的商业发票登记（待验证：尚未登记、跨期登记或数据同步差异）；不据此认定违规或漏记",
                ))
            continue

        if not confirmed:
            if drafts and not voids:
                status, category = "draft_only", "pending"
                note = "仅有草稿发票（status=draft），尚未确认，不作为有效结算/开票凭证；需财务确认或补登"
            elif voids and not drafts:
                status, category = "voided_only", "hypothesis"
                note = "仅有已作废发票（status=void），不计入有效结算；待核对作废原因与是否需重开"
            else:
                status, category = "draft_only", "pending"
                note = "仅有草稿/作废发票（无 confirmed），均不作为有效结算凭证；需财务确认或补登"
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=None, valid_invoice_amount=None,
                valid_invoice_currency=None, diff=None, check_status=status,
                category=category, note=note,
            ))
            continue

        if len(confirmed) > 1:
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=None, valid_invoice_amount=None,
                valid_invoice_currency=None, diff=None, check_status="multiple_confirmed",
                category="hypothesis",
                note=f"同一订单存在 {len(confirmed)} 张 confirmed 发票（接口约束应至多一张）：仅列示不合并，需逐张核对",
            ))
            continue

        inv, idx = confirmed[0]
        inv_no = invoice_nos[idx] or None
        inv_amount = amounts[idx]
        inv_currency = currencies[idx]
        if gross is None:
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=inv_no, valid_invoice_amount=inv_amount,
                valid_invoice_currency=inv_currency, diff=None, check_status="unpriced_order",
                category="pending",
                note=f"缺 economics 经济快照，无法核对已确认发票 {inv_no or idx} 的金额/币种",
            ))
            continue
        extra_note = ""
        if drafts or voids:
            extra_note = f"；另含草稿 {len(drafts)} 张 / 作废 {len(voids)} 张（不计有效）"
        if inv_currency != currency:
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=inv_no, valid_invoice_amount=inv_amount,
                valid_invoice_currency=inv_currency, diff=None, check_status="currency_mismatch",
                category="hypothesis",
                note=(
                    f"订单币种 {currency} 与已确认发票 {inv_no or idx} 币种 {inv_currency} 不一致，未做金额比较"
                    + extra_note
                ),
            ))
            continue
        diff = quantize_cent(gross - inv_amount) if inv_amount is not None else None
        if inv_amount is None:
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=inv_no, valid_invoice_amount=None,
                valid_invoice_currency=inv_currency, diff=None, check_status="amount_difference",
                category="pending",
                note=f"已确认发票 {inv_no or idx} 金额缺失，无法比较" + extra_note,
            ))
        elif diff == 0:
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=inv_no, valid_invoice_amount=inv_amount,
                valid_invoice_currency=inv_currency, diff=diff, check_status="matched",
                category="confirmed",
                note="已确认发票币种与金额同订单毛额（gross）一致；仅作发票登记佐证，不替代应收/收款核对" + extra_note,
            ))
        else:
            rows.append(InvoiceCheckRow(
                **base, valid_invoice_no=inv_no, valid_invoice_amount=inv_amount,
                valid_invoice_currency=inv_currency, diff=diff, check_status="amount_difference",
                category="hypothesis",
                note=(
                    f"订单毛额 {gross} 与已确认发票 {inv_no or idx} 金额 {inv_amount} 差额 {diff}（订单−发票）："
                    "待核对开票口径（含折扣/运费/部分开票）与登记时点；不认定少开票或漏记" + extra_note
                ),
            ))
    return tuple(rows)


def invoice_status_counts(rows: Sequence[InvoiceCheckRow]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.check_status] = counts.get(row.check_status, 0) + 1
    return counts


__all__ = [
    "INVOICE_CHECK_LABELS",
    "InvoiceCheckRow",
    "invoice_status_counts",
    "match_order_invoices",
]
