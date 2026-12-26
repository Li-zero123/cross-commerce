"""财务对账 Agent · 输入构造：演示金样（03_profit_recon_erp_mapping §4 示例）/ 真实 ERP（只读 GET）。

数据源（真实 ERP，9 个只读接口）：
- /sales-orders（q + field=sku 可按 SKU 过滤；economics 为利润桥主数据源，仅部分订单返回）；
- /sales-report?kind=profit（服务端贡献利润汇总，仅作报表口径对照）；
- /exchange-rates（当前/未来汇率配置，仅展示，不回填历史订单）；
- /exchange-rates/history（逐单历史汇率证据，按 order_sn 查询）；
- /accounts-receivable（按 order_sn 逐单查询；实测 limit 上限 100）；
- /commercial-invoices（status 汇总；并可按 source_resource=sales-orders + source_id 逐单查询，已实测可用）；
- /sales-returns（退款单按 order_id 查询退货单与 refund_view）；
- /accounts-payable（应付参考查询，不参与销售结算对账）；
- /ad-traffic（店铺/活动级广告，单 SKU 不摊入 → 扣费范围表标「未扣」）。

限制（如实记录在 evidence 中）：
- 单次最多核对 `max_orders` 单（默认 200，最大 500），超出即截断并记录；需扩大范围时缩小日期区间或指定 SKU；
- 应收逐单查询（每单 1 次）；有 economics 的订单逐单拉历史汇率证据；
- 缺 economics 的订单不计算预期/利润，不按 0。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Mapping, Sequence

from src.domain.errors import ERPError

DEMO_SKU = "SKU-A"
DEMO_DATE_FROM = date(2026, 1, 1)
DEMO_DATE_TO = date(2026, 1, 31)
ERP_DEFAULT_SKU = "TEE-RD-XL"
ERP_DEFAULT_DATE_FROM = date(2025, 12, 1)
ERP_DEFAULT_DATE_TO = date(2025, 12, 7)
ERP_ORDER_PAGE_SIZE = 200
ERP_MAX_ORDERS_DEFAULT = 200
ERP_MAX_ORDERS_LIMIT = 500
ERP_AR_QUERY_LIMIT = 10
ERP_RETURNS_PAGE_LIMIT = 20
ERP_INVOICE_QUERY_LIMIT = 20


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _error_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:180]}"


@dataclass(frozen=True)
class FinanceInputs:
    source: str  # "demo" | "erp"
    sku: str
    date_from: date
    date_to: date
    orders: tuple[dict[str, Any], ...]
    receivables: dict[str, tuple[dict[str, Any], ...]] = field(default_factory=dict)
    receivable_errors: dict[str, str] = field(default_factory=dict)
    extra_receivables: tuple[dict[str, Any], ...] = ()
    fx_history: dict[str, dict[str, Any]] = field(default_factory=dict)
    fx_history_errors: dict[str, str] = field(default_factory=dict)
    returns_by_order_id: dict[str, tuple[dict[str, Any], ...]] = field(default_factory=dict)
    invoices_by_order_id: dict[str, tuple[dict[str, Any], ...]] = field(default_factory=dict)
    invoice_errors: dict[str, str] = field(default_factory=dict)
    report_profit: dict[str, Any] | None = None
    report_error: str | None = None
    exchange_rates_config: dict[str, Any] | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def params_key(self) -> str:
        return f"{self.source}|{self.sku.strip().lower()}|{self.date_from.isoformat()}|{self.date_to.isoformat()}"


# ------------------------------------------------------------------ 演示金样
def _demo_order(
    order_id: int,
    order_sn: str,
    order_time: str,
    *,
    status_text: str = "已完成",
    payment_status: str = "已支付",
    refund_status: str = "无",
    amount: float,
    economics: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "id": order_id,
        "order_sn": order_sn,
        "order_time": order_time,
        "currency": "USD",
        "amount": amount,
        "status_text": status_text,
        "payment_status": payment_status,
        "refund_status": refund_status,
        "item_list": [{"sku": DEMO_SKU, "quantity": 1, "unit_price": amount}],
        "economics": economics,
    }


_DEMO_ORDERS: tuple[dict[str, Any], ...] = (
    _demo_order(
        9001, "SO-DEMO-0001", "2026-01-10 10:00:00", amount=100.0,
        economics={
            "order_sn": "SO-DEMO-0001", "gross_cents": 10000, "refund_cents": 0, "fee_cents": 1000,
            "settlement_cents": 9000, "cogs_cny_cents": 7000, "fx_cny_per_usd": 7.0,
        },
    ),
    _demo_order(
        9002, "SO-DEMO-0002", "2026-01-12 11:00:00", amount=50.0,
        economics={
            "order_sn": "SO-DEMO-0002", "gross_cents": 5000, "refund_cents": 0, "fee_cents": 500,
            "settlement_cents": 4500, "cogs_cny_cents": 3500, "fx_cny_per_usd": 7.0,
        },
    ),
    _demo_order(
        9003, "SO-DEMO-0003", "2026-01-15 09:00:00", status_text="已退款", refund_status="已退款", amount=40.0,
        economics={
            "order_sn": "SO-DEMO-0003", "gross_cents": 4000, "refund_cents": 4000, "fee_cents": 0,
            "settlement_cents": 0, "cogs_cny_cents": 0, "fx_cny_per_usd": 7.0,
        },
    ),
    _demo_order(
        9004, "SO-DEMO-0004", "2026-01-18 15:00:00", amount=20.0, economics=None,
    ),
)

_DEMO_RECEIVABLES: dict[str, tuple[dict[str, Any], ...]] = {
    "SO-DEMO-0001": (
        {
            "id": 900101, "source_resource": "sales-orders", "order_sn": "SO-DEMO-0001", "counterparty": "Demo Buyer A",
            "currency": "USD", "ordered_amount": "100.00", "due_amount": "95.00", "recorded_paid": None,
            "reversed_amount": None, "balance": None, "evidence_status": "mismatch", "voucher_ids": [900101],
            "order_status": "已完成",
        },
    ),
    "SO-DEMO-0002": (
        {
            "id": 900102, "source_resource": "sales-orders", "order_sn": "SO-DEMO-0002", "counterparty": "Demo Buyer B",
            "currency": "USD", "ordered_amount": "50.00", "due_amount": "50.00", "recorded_paid": "50.00",
            "reversed_amount": "0.00", "balance": "0.00", "evidence_status": "verified", "voucher_ids": [900102],
            "order_status": "已完成",
        },
    ),
    "SO-DEMO-0003": (
        {
            "id": 900103, "source_resource": "sales-orders", "order_sn": "SO-DEMO-0003", "counterparty": "Demo Buyer C",
            "currency": "USD", "ordered_amount": "40.00", "due_amount": "40.00", "recorded_paid": None,
            "reversed_amount": None, "balance": None, "evidence_status": "mismatch", "voucher_ids": [900103, 900104],
            "order_status": "已退款",
        },
    ),
    "SO-DEMO-0004": (
        {
            "id": 900105, "source_resource": "sales-orders", "order_sn": "SO-DEMO-0004", "counterparty": "Demo Buyer D",
            "currency": "USD", "ordered_amount": "20.00", "due_amount": "20.00", "recorded_paid": "20.00",
            "reversed_amount": "0.00", "balance": "0.00", "evidence_status": "verified", "voucher_ids": [900105],
            "order_status": "已完成",
        },
    ),
}

_DEMO_INVOICES: dict[str, tuple[dict[str, Any], ...]] = {
    "9001": (
        {
            "id": 910001, "invoice_no": "CI-S-DEMO-0001", "document_type": "commercial_invoice",
            "source_resource": "sales-orders", "source_id": 9001, "direction": "sales",
            "source_order_no": "SO-DEMO-0001", "currency": "USD", "amount": "100.00",
            "status": "confirmed", "issue_date": "2026-01-10", "version": 2,
        },
    ),
    "9002": (
        {
            "id": 910002, "invoice_no": "CI-S-DEMO-0002", "document_type": "commercial_invoice",
            "source_resource": "sales-orders", "source_id": 9002, "direction": "sales",
            "source_order_no": "SO-DEMO-0002", "currency": "USD", "amount": "50.00",
            "status": "draft", "issue_date": "2026-01-12", "version": 1,
        },
    ),
    "9003": (
        {
            "id": 910003, "invoice_no": "CI-S-DEMO-0003", "document_type": "commercial_invoice",
            "source_resource": "sales-orders", "source_id": 9003, "direction": "sales",
            "source_order_no": "SO-DEMO-0003", "currency": "USD", "amount": "40.00",
            "status": "void", "issue_date": "2026-01-15", "version": 2,
        },
    ),
}

_DEMO_EXTRA_RECEIVABLE: dict[str, Any] = {
    "id": 900199, "source_resource": "sales-orders", "order_sn": "SO-DEMO-EXT-01", "counterparty": "Demo Buyer EXT",
    "currency": "USD", "ordered_amount": "30.00", "due_amount": "30.00", "recorded_paid": None,
    "reversed_amount": None, "balance": None, "evidence_status": "verified", "voucher_ids": [900199],
    "order_status": "已完成",
}


def build_demo_finance_inputs() -> FinanceInputs:
    """演示金样（字段形状与真实 ERP 一致）：毛额 100 + 50 → 净销售 150、贡献利润 120、贡献率 80%（§4.2）。"""
    fx_history: dict[str, dict[str, Any]] = {}
    for order in _DEMO_ORDERS:
        if order.get("economics") is None:
            continue
        fx_history[str(order["order_sn"])] = {
            "order_sn": order["order_sn"],
            "date": str(order["order_time"])[:10],
            "base_currency": "USD",
            "quote_currency": "CNY",
            "rate": "7",
            "source": "order_economics",
            "evidence_status": "matched",
        }
    return_ = {
        "return_no": "RMA-DEMO-0003",
        "order_id": 9003,
        "state": "refunded",
        "refund_amount": "40.00",
        "quality_list": [{"sku": DEMO_SKU, "good_qty": 1, "bad_qty": 0}],
        "refund_view": {
            "order_sn": "SO-DEMO-0003",
            "requested": {"amount": "40.00", "currency": "USD"},
            "authorized": {"amount": "40.00", "currency": "USD"},
            "actual": {"amount": "40.00", "currency": "USD"},
            "evidence_status": "matched",
        },
    }
    report = {
        "source_count": 4,
        "metrics": [
            ["净结算（USD）", "135.00", "含退款与平台费用"],
            ["平台费用（USD）", "15.00", "逐单费用"],
            ["售出成本（USD）", "15.00", "采购成本按逐单汇率折算"],
            ["贡献利润（USD）", "120.00", "未扣广告、头程和管理费；缺明细 1 单"],
        ],
        "summary": {
            "headers": ["期间", "订单数", "贡献利润（USD）", "店铺"],
            "rows": [["2026-01 · USD", 4, "120.00", "演示店铺（合成数据）"]],
        },
    }
    return FinanceInputs(
        source="demo",
        sku=DEMO_SKU,
        date_from=DEMO_DATE_FROM,
        date_to=DEMO_DATE_TO,
        orders=_DEMO_ORDERS,
        receivables=_DEMO_RECEIVABLES,
        extra_receivables=(_DEMO_EXTRA_RECEIVABLE,),
        fx_history=fx_history,
        returns_by_order_id={"9003": (return_,)},
        invoices_by_order_id=_DEMO_INVOICES,
        report_profit=report,
        exchange_rates_config={
            "items": [{
                "base_currency": "USD", "quote_currency": "CNY", "effective_date": "2025-12-31",
                "rate": "7.00000000", "reason": "演示配置（仅未来/当前换算，不回填历史订单）", "version": 1,
            }],
            "total": 1,
        },
        evidence={
            "source": "演示金样（03_profit_recon_erp_mapping.md §4：SKU-A / 2026-01，合成数据）",
            "orders": len(_DEMO_ORDERS),
            "notes": [
                "演示覆盖：两笔可计算订单（100 / 50）→ 净销售 150、贡献利润 120、贡献率 80%",
                "一笔退款单（SO-DEMO-0003）→ 利润桥计入净销售扣减；结算对账分流单独核对",
                "一笔缺 economics（SO-DEMO-0004）→ 不按 0 成本、不计算预期，列待补明细",
                "应收：SO-DEMO-0001 diff=+5.00（应收少记，mismatch 待核实）、SO-DEMO-0002 对平、SO-DEMO-EXT-01 有结算无预期",
                "发票（合成）：SO-DEMO-0001 confirmed 100.00 一致；SO-DEMO-0002 仅草稿（未确认）；SO-DEMO-0003 已作废；SO-DEMO-0004 无 economics 未核对",
                "报表口径（合成）：净结算 135 / 费用 15 / 售出成本 15 / 贡献利润 120，与订单复算一致（缺明细 1 单）",
            ],
        },
    )


# ------------------------------------------------------------------ 真实 ERP
def _trim_text(value: Any) -> str:
    return str(value or "").strip()


def build_erp_finance_inputs(
    erp: Any,
    *,
    sku: str | None = None,
    date_from: Any,
    date_to: Any,
    max_orders: int = ERP_MAX_ORDERS_DEFAULT,
    extra_order_sns: Sequence[str] = (),
    include_report: bool = True,
) -> FinanceInputs:
    """真实 ERP 只读构造财务对账输入（订单 + 应收 + 历史汇率证据 + 退货单 + 报表口径）。"""
    d1 = _coerce_date(date_from)
    d2 = _coerce_date(date_to)
    if d1 > d2:
        raise ValueError(f"开始日期 {d1} 晚于结束日期 {d2}")
    limit = max(1, min(int(max_orders), ERP_MAX_ORDERS_LIMIT))
    sku_text = _trim_text(sku).upper() if _trim_text(sku).upper() != "ALL" else ""

    base_params: dict[str, Any] = {"date_from": d1.isoformat(), "date_to": d2.isoformat()}
    if sku_text:
        base_params.update({"q": sku_text, "field": "sku"})

    orders: list[dict[str, Any]] = []
    offset = 0
    pages = 0
    total: int | None = None
    while len(orders) < limit:
        page_limit = min(ERP_ORDER_PAGE_SIZE, limit - len(orders))
        raw = erp.query_raw("sales_orders", {**base_params, "limit": page_limit, "offset": offset})
        items = [dict(x) for x in (raw.get("items") or []) if isinstance(x, Mapping)]
        if isinstance(raw.get("total"), int):
            total = raw["total"]
        orders.extend(items)
        offset += len(items)
        pages += 1
        if not items or len(items) < page_limit:
            break
        if total is not None and offset >= total:
            break
    truncated = bool(total is not None and len(orders) < total)

    receivables: dict[str, tuple[dict[str, Any], ...]] = {}
    receivable_errors: dict[str, str] = {}
    fx_history: dict[str, dict[str, Any]] = {}
    fx_history_errors: dict[str, str] = {}
    returns_by_order_id: dict[str, tuple[dict[str, Any], ...]] = {}
    returns_errors: dict[str, str] = {}
    invoices_by_order_id: dict[str, tuple[dict[str, Any], ...]] = {}
    invoice_errors: dict[str, str] = {}
    ar_requests = 0
    history_requests = 0
    returns_requests = 0
    invoice_requests = 0

    for order in orders:
        sn = _trim_text(order.get("order_sn"))
        if not sn:
            continue
        ar_requests += 1
        try:
            raw_ar = erp.query_raw("accounts_receivable", {"order_sn": sn, "limit": ERP_AR_QUERY_LIMIT})
            receivables[sn] = tuple(dict(x) for x in (raw_ar.get("items") or []) if isinstance(x, Mapping))
        except ERPError as exc:
            receivable_errors[sn] = _error_text(exc)

        econ = order.get("economics")
        if isinstance(econ, Mapping):
            history_requests += 1
            try:
                raw_hist = erp.query_raw("exchange_rates_history", {"order_sn": sn, "limit": 1})
                hist_items = [dict(x) for x in (raw_hist.get("items") or []) if isinstance(x, Mapping)]
                if hist_items:
                    fx_history[sn] = hist_items[0]
            except ERPError as exc:
                fx_history_errors[sn] = _error_text(exc)

        if order.get("id") is not None:
            invoice_requests += 1
            oid = str(order.get("id"))
            try:
                raw_inv = erp.query_raw(
                    "commercial_invoices",
                    {
                        "source_resource": "sales-orders",
                        "source_id": order.get("id"),
                        "limit": ERP_INVOICE_QUERY_LIMIT,
                    },
                )
                invoices_by_order_id[oid] = tuple(
                    dict(x) for x in (raw_inv.get("items") or []) if isinstance(x, Mapping)
                )
            except ERPError as exc:
                invoice_errors[oid] = _error_text(exc)

        refund_raw = econ.get("refund_cents") if isinstance(econ, Mapping) else None
        is_refund = False
        if isinstance(refund_raw, (int, float, str)):
            try:
                is_refund = Decimal(str(refund_raw)) > 0
            except Exception:  # noqa: BLE001 - 非数值按非退款处理
                is_refund = False
        if not is_refund:
            is_refund = "退款" in str(order.get("status_text") or "") or "退款" in str(order.get("refund_status") or "")
        if is_refund and order.get("id") is not None:
            oid = str(order.get("id"))
            returns_requests += 1
            try:
                raw_ret = erp.query_raw("sales_returns", {"order_id": order.get("id"), "limit": ERP_RETURNS_PAGE_LIMIT})
                returns_by_order_id[oid] = tuple(dict(x) for x in (raw_ret.get("items") or []) if isinstance(x, Mapping))
            except ERPError as exc:
                returns_errors[oid] = _error_text(exc)

    known_sns = {_trim_text(o.get("order_sn")) for o in orders}
    extra_receivables: list[dict[str, Any]] = []
    extra_errors: dict[str, str] = {}
    extra_requests = 0
    for raw_sn in extra_order_sns or ():
        sn = _trim_text(raw_sn)
        if not sn or sn in known_sns:
            continue
        known_sns.add(sn)
        extra_requests += 1
        try:
            raw_ar = erp.query_raw("accounts_receivable", {"order_sn": sn, "limit": ERP_AR_QUERY_LIMIT})
            extra_receivables.extend(
                dict(x) for x in (raw_ar.get("items") or []) if isinstance(x, Mapping)
            )
        except ERPError as exc:
            extra_errors[sn] = _error_text(exc)

    report_profit: dict[str, Any] | None = None
    report_error: str | None = None
    if include_report:
        report_params: dict[str, Any] = {"kind": "profit", "date_from": d1.isoformat(), "date_to": d2.isoformat()}
        if sku_text:
            report_params["sku"] = sku_text
        try:
            report_profit = erp.query_raw("sales_report", report_params)
        except ERPError as exc:
            report_error = _error_text(exc)

    rates_config: dict[str, Any] | None = None
    rates_error: str | None = None
    try:
        rates_config = erp.query_raw("exchange_rates", {"limit": 20})
    except ERPError as exc:
        rates_error = _error_text(exc)

    invoice_totals: dict[str, Any] = {}
    for status_value in ("draft", "confirmed", "void"):
        try:
            raw_inv = erp.query_raw("commercial_invoices", {"status": status_value, "limit": 1})
            invoice_totals[status_value] = raw_inv.get("total")
        except ERPError:
            invoice_totals[status_value] = None

    query_count = pages + ar_requests + history_requests + returns_requests + extra_requests + invoice_requests
    query_count += (1 if include_report else 0) + 1 + 3

    evidence: dict[str, Any] = {
        "source": "真实 ERP（只读 GET）",
        "order_filter": {
            "q": sku_text or None,
            "field": "sku" if sku_text else None,
            "date_from": d1.isoformat(),
            "date_to": d2.isoformat(),
            "note": "sales-orders 实测支持 q + field=sku 按 SKU 过滤（2026-12-25 复核）",
        },
        "orders_total": total,
        "orders_fetched": len(orders),
        "orders_truncated": truncated,
        "max_orders": limit,
        "order_pages": pages,
        "ar_queried": len(receivables),
        "ar_errors": receivable_errors,
        "extra_receivable_sns": [_trim_text(s) for s in extra_order_sns or () if _trim_text(s)],
        "extra_receivable_errors": extra_errors,
        "fx_history_queried": len(fx_history),
        "fx_history_errors": fx_history_errors,
        "returns_orders": len(returns_by_order_id),
        "returns_errors": returns_errors,
        "invoice_queried_orders": invoice_requests,
        "invoice_orders_with_records": sum(1 for v in invoices_by_order_id.values() if v),
        "invoice_errors": invoice_errors,
        "report_source_count": (report_profit or {}).get("source_count") if isinstance(report_profit, Mapping) else None,
        "report_error": report_error,
        "exchange_rates_error": rates_error,
        "invoice_status_totals": invoice_totals,
        "query_count": query_count,
        "limits": [
            "accounts-receivable / accounts-payable 实测 limit 上限 100（101 返回 400 分页参数越界）；按 order_sn 逐单查询",
            "应收记录无期间字段：周期按订单归属月归属，无法独立验证跨期",
            "应收/应付列表不做全量扫描（total 约 115 万 / 1565）；「有结算无预期」需通过额外单号或演示金样覆盖",
            "commercial-invoices 实测支持 source_resource=sales-orders + source_id 按订单 ID 逐单查询（OpenAPI v5.1.0 / 2026-12-26 实测）；void 不计有效结算，发票一致不等于已收款",
            "sales-orders.economics 仅部分订单返回：缺失订单不按 0 成本/0 预期计算，列待补明细",
            "sales-report metrics 为展示型字符串，仅作口径对照；金额计算以订单 economics 明细为准",
        ],
    }
    if truncated and total is not None:
        evidence["truncation_note"] = (
            f"订单共 {total} 条，本次仅核对前 {len(orders)} 条（max_orders={limit}）；"
            "如需扩大范围请缩小日期区间或指定 SKU。"
        )

    return FinanceInputs(
        source="erp",
        sku=sku_text,
        date_from=d1,
        date_to=d2,
        orders=tuple(orders),
        receivables=receivables,
        receivable_errors=receivable_errors,
        extra_receivables=tuple(extra_receivables),
        fx_history=fx_history,
        fx_history_errors=fx_history_errors,
        returns_by_order_id=returns_by_order_id,
        invoices_by_order_id=invoices_by_order_id,
        invoice_errors=invoice_errors,
        report_profit=report_profit,
        report_error=report_error,
        exchange_rates_config=rates_config,
        evidence=evidence,
    )


def query_payable_preview(erp: Any, order_sn: str, *, limit: int = ERP_AR_QUERY_LIMIT) -> dict[str, Any]:
    """应付账款参考查询（采购成本侧；不参与本页销售结算对账差异）。"""
    sn = _trim_text(order_sn)
    if not sn:
        raise ValueError("应付单号不能为空")
    raw = erp.query_raw("accounts_payable", {"order_sn": sn, "limit": limit})
    items = [dict(x) for x in (raw.get("items") or []) if isinstance(x, Mapping)]
    notes = [
        "应付账款为采购成本侧参考：已作废 / 待提交采购单的应付不得计入已确认应付（联合 /purchase-orders.custom_order_sn 核对）",
        "AP 不参与本页销售结算对账差异；仅按 order_sn 精确查询",
        "accounts-payable 实测 limit 上限 100",
    ]
    return {"order_sn": sn, "total": raw.get("total"), "items": items, "notes": notes}


__all__ = [
    "DEMO_DATE_FROM",
    "DEMO_DATE_TO",
    "DEMO_SKU",
    "ERP_DEFAULT_DATE_FROM",
    "ERP_DEFAULT_DATE_TO",
    "ERP_DEFAULT_SKU",
    "ERP_MAX_ORDERS_DEFAULT",
    "ERP_MAX_ORDERS_LIMIT",
    "FinanceInputs",
    "build_demo_finance_inputs",
    "build_erp_finance_inputs",
    "query_payable_preview",
]
