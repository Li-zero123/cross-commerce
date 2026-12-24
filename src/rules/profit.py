"""利润桥、汇率校验、多 SKU 合计与敏感性分析（FR-043~FR-046、FR-053；§9.3）。

- 净销售 = 标价销售 − 折扣 − 退款；
- 贡献利润 = 净销售 − 商品成本 − 平台费 − 履约费 − 广告费；
- 贡献率 = 贡献利润 ÷ 净销售（先汇总金额再算比率）；净销售 ≤ 0 或成本缺失 → 比率 null 并说明；
- 汇率方向固定 1 USD = rate CNY；缺来源/日期/汇率 → 停止，不用今天汇率、不默认按 1；
- 历史订单只按该单保存的汇率核算，独立未来汇率配置不改变历史订单；
- 敏感性：每次只改单一因素（广告 +50 / 退款 +50 / 成本 +50 → 利润 300→250），责任动作不同。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Sequence

from src.domain.errors import DataMissingError
from src.domain.money import format_percent, percent, quantize_cent, to_decimal

FX_DIRECTION = "1 USD = rate CNY"


@dataclass(frozen=True)
class ProfitBridge:
    currency: str
    price: Decimal
    discount: Decimal
    refund: Decimal
    net_sales: Decimal
    product_cost: Decimal | None
    platform_fee: Decimal | None
    fulfillment_fee: Decimal | None
    ad_fee: Decimal | None
    contribution_profit: Decimal | None
    contribution_rate_pct: Decimal | None
    status: str  # "OK" | "INCOMPLETE" | "RATE_UNDEFINED"
    note: str | None
    missing_cost_fields: tuple[str, ...]

    @property
    def contribution_rate_text(self) -> str | None:
        if self.contribution_rate_pct is None:
            return None
        return f"{self.contribution_rate_pct}%"


def build_profit_bridge(
    *,
    price: object,
    discount: object = Decimal("0"),
    refund: object = Decimal("0"),
    product_cost: object | None = None,
    platform_fee: object | None = None,
    fulfillment_fee: object | None = None,
    ad_fee: object | None = None,
    currency: str = "USD",
) -> ProfitBridge:
    price_dec = to_decimal(price)
    discount_dec = to_decimal(discount)
    refund_dec = to_decimal(refund)
    net_sales = quantize_cent(price_dec - discount_dec - refund_dec)

    cost_items = {
        "product_cost": product_cost,
        "platform_fee": platform_fee,
        "fulfillment_fee": fulfillment_fee,
        "ad_fee": ad_fee,
    }
    missing = tuple(name for name, value in cost_items.items() if value is None)
    if missing:
        return ProfitBridge(
            currency=currency,
            price=price_dec,
            discount=discount_dec,
            refund=refund_dec,
            net_sales=net_sales,
            product_cost=to_decimal(product_cost) if product_cost is not None else None,
            platform_fee=to_decimal(platform_fee) if platform_fee is not None else None,
            fulfillment_fee=to_decimal(fulfillment_fee) if fulfillment_fee is not None else None,
            ad_fee=to_decimal(ad_fee) if ad_fee is not None else None,
            contribution_profit=None,
            contribution_rate_pct=None,
            status="INCOMPLETE",
            note=f"缺失成本项：{', '.join(missing)}；不输出利润率，不将缺成本按 0 处理",
            missing_cost_fields=missing,
        )

    costs = {
        "product_cost": to_decimal(product_cost),
        "platform_fee": to_decimal(platform_fee),
        "fulfillment_fee": to_decimal(fulfillment_fee),
        "ad_fee": to_decimal(ad_fee),
    }
    contribution = quantize_cent(
        net_sales - costs["product_cost"] - costs["platform_fee"] - costs["fulfillment_fee"] - costs["ad_fee"]
    )
    if net_sales <= 0:
        return ProfitBridge(
            currency=currency,
            price=price_dec,
            discount=discount_dec,
            refund=refund_dec,
            net_sales=net_sales,
            contribution_profit=contribution,
            contribution_rate_pct=None,
            status="RATE_UNDEFINED",
            note="净销售 ≤ 0，不输出贡献率（返回 null）",
            missing_cost_fields=(),
            **costs,
        )
    rate = percent(contribution, net_sales)
    return ProfitBridge(
        currency=currency,
        price=price_dec,
        discount=discount_dec,
        refund=refund_dec,
        net_sales=net_sales,
        contribution_profit=contribution,
        contribution_rate_pct=rate,
        status="OK",
        note=None,
        missing_cost_fields=(),
        **costs,
    )


# --------------------------------------------------------------------------- 汇率
@dataclass(frozen=True)
class FxConversion:
    cny_amount: Decimal | None
    rate: Decimal | None
    usd_amount: Decimal | None
    direction: str
    fx_source: str | None
    fx_date: str | None
    stop_code: str | None
    message: str | None

    @property
    def stopped(self) -> bool:
        return self.stop_code is not None


def _normalize_date_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def convert_cny_to_usd(
    cny_amount: object,
    rate: object | None,
    *,
    fx_source: object | None,
    fx_date: object | None,
) -> FxConversion:
    """CNY ÷ rate = USD；缺 fx_source / fx_date / 无效汇率即停。"""
    cny = to_decimal(cny_amount)
    source_text = str(fx_source).strip() if fx_source is not None else ""
    date_text = _normalize_date_text(fx_date)
    if not source_text:
        return FxConversion(
            cny, None, None, FX_DIRECTION, None, date_text, "missing_fx_source",
            "缺汇率来源 fx_source：停止折算，不使用默认值",
        )
    if date_text is None:
        return FxConversion(
            cny, None, None, FX_DIRECTION, source_text, None, "missing_fx_date",
            "缺汇率日期 fx_date 或日期无效：停止折算，不使用今天日期",
        )
    if rate is None or (isinstance(rate, str) and not rate.strip()):
        return FxConversion(
            cny, None, None, FX_DIRECTION, source_text, date_text, "invalid_fx_rate",
            "汇率 rate 缺失：停止折算，不默认按 1",
        )
    try:
        rate_dec = to_decimal(rate)
    except ValueError:
        rate_dec = Decimal("0")
    if rate_dec <= 0:
        return FxConversion(
            cny, None, None, FX_DIRECTION, source_text, date_text, "invalid_fx_rate",
            "汇率 rate 无效（≤ 0）：停止折算",
        )
    usd = quantize_cent(cny / rate_dec)
    return FxConversion(cny, rate_dec, usd, FX_DIRECTION, source_text, date_text, None, None)


@dataclass(frozen=True)
class OrderFxEvidence:
    order_sn: str
    base_currency: str | None
    quote_currency: str | None
    rate: object | None
    fx_date: object | None
    fx_source: object | None
    evidence_status: str | None = None


@dataclass(frozen=True)
class OrderFxResolution:
    order_sn: str
    status: str  # "OK" | "STOPPED"
    stop_code: str | None
    message: str | None
    rate: Decimal | None
    fx_date: str | None
    fx_source: str | None
    evidence_status: str | None
    used_current_config: bool
    note: str | None


def resolve_order_fx(
    saved: OrderFxEvidence | None,
    *,
    current_rate: object | None = None,
    note: str | None = None,
) -> OrderFxResolution:
    """历史订单汇率解析：只用该单保存证据；永不使用当前/未来汇率配置回填。"""
    fallback_note = "独立未来汇率配置不改变历史订单；未使用 current_rate 回填"
    if saved is None:
        return OrderFxResolution(
            "", "STOPPED", "missing_fx_evidence",
            "缺该单历史汇率记录：停止，不使用当前汇率配置、不默认按 1",
            None, None, None, None, False, note or fallback_note,
        )
    evidence_date = _normalize_date_text(saved.fx_date)
    evidence_source = str(saved.fx_source).strip() if saved.fx_source is not None else None
    if (saved.evidence_status or "").strip().lower() == "missing" or saved.rate is None:
        reason = "缺历史汇率证据" if (saved.evidence_status or "").lower() == "missing" else "历史汇率 rate 为空"
        return OrderFxResolution(
            saved.order_sn, "STOPPED", "missing_fx_evidence",
            f"{reason}（evidence_status={saved.evidence_status!r}）：停止核算；不用当前汇率或默认按 1",
            None, evidence_date, evidence_source or None, saved.evidence_status, False,
            note or fallback_note,
        )
    if (saved.base_currency or "").upper() != "USD" or (saved.quote_currency or "").upper() != "CNY":
        return OrderFxResolution(
            saved.order_sn, "STOPPED", "invalid_fx_direction",
            f"汇率方向必须为 {FX_DIRECTION}，实际为 {saved.base_currency}/{saved.quote_currency}",
            None, evidence_date, evidence_source or None, saved.evidence_status, False, note,
        )
    if not evidence_source:
        return OrderFxResolution(
            saved.order_sn, "STOPPED", "missing_fx_source", "缺汇率来源 fx_source：停止折算",
            None, evidence_date, None, saved.evidence_status, False, note,
        )
    if evidence_date is None:
        return OrderFxResolution(
            saved.order_sn, "STOPPED", "missing_fx_date", "缺汇率日期 fx_date 或日期无效：停止折算",
            None, None, evidence_source, saved.evidence_status, False, note,
        )
    try:
        rate_dec = to_decimal(saved.rate)
    except ValueError:
        rate_dec = Decimal("0")
    if rate_dec <= 0:
        return OrderFxResolution(
            saved.order_sn, "STOPPED", "invalid_fx_rate", "历史汇率无效（≤ 0）：停止折算",
            None, evidence_date, evidence_source, saved.evidence_status, False, note,
        )
    return OrderFxResolution(
        saved.order_sn, "OK", None, None, rate_dec, evidence_date, evidence_source,
        saved.evidence_status, False, note or fallback_note,
    )


# --------------------------------------------------------------------------- 多 SKU 合计
@dataclass(frozen=True)
class SkuContribution:
    sku: str
    net_sales: object | None
    contribution: object | None
    currency: str = "USD"
    complete: bool = True


@dataclass(frozen=True)
class SkuAggregation:
    status: str  # "OK" | "INCOMPLETE" | "CURRENCY_MISMATCH" | "RATE_UNDEFINED"
    total_net_sales: Decimal | None
    total_contribution: Decimal | None
    contribution_rate_pct: Decimal | None
    row_mean_rate_pct: Decimal | None
    note: str | None
    sku_rates: tuple[dict[str, object], ...]


def aggregate_sku_contribution(rows: Sequence[SkuContribution]) -> SkuAggregation:
    """先汇总金额再算比率；禁止对各行利润率取算术平均。"""
    if not rows:
        raise ValueError("至少需要一个 SKU 行")
    currencies = {r.currency for r in rows}
    if len(currencies) > 1:
        return SkuAggregation(
            "CURRENCY_MISMATCH", None, None, None, None,
            f"不同币种不可合并：{sorted(currencies)}", (),
        )
    incomplete = [r.sku for r in rows if not r.complete or r.net_sales is None or r.contribution is None]
    if incomplete:
        return SkuAggregation(
            "INCOMPLETE", None, None, None, None,
            f"关键成本/金额缺失：{', '.join(incomplete)}；不输出利润率", (),
        )

    sku_rates: list[dict[str, object]] = []
    row_rates: list[Decimal] = []
    total_net = Decimal("0")
    total_contrib = Decimal("0")
    for row in rows:
        net = to_decimal(row.net_sales)
        contrib = to_decimal(row.contribution)
        total_net += net
        total_contrib += contrib
        rate = percent(contrib, net)
        if rate is not None:
            row_rates.append(rate)
        sku_rates.append({"sku": row.sku, "net_sales": net, "contribution": contrib, "rate_pct": rate})

    total_net = quantize_cent(total_net)
    total_contrib = quantize_cent(total_contrib)
    row_mean = (
        (sum(row_rates, Decimal("0")) / Decimal(len(row_rates))).quantize(Decimal("0.01"))
        if row_rates
        else None
    )
    if total_net <= 0 or any(
        to_decimal(r.net_sales) <= 0 for r in rows
    ):
        return SkuAggregation(
            "RATE_UNDEFINED", total_net, total_contrib, None, row_mean,
            "存在净销售 ≤ 0 的 SKU，不输出正常利润率（返回 null）", tuple(sku_rates),
        )
    weighted = percent(total_contrib, total_net)
    return SkuAggregation(
        "OK", total_net, total_contrib, weighted, row_mean, None, tuple(sku_rates)
    )


# --------------------------------------------------------------------------- 敏感性
_FACTOR_META: dict[str, dict[str, str]] = {
    "refund": {
        "label": "退款",
        "action": "核查退款原因与售后工单，区分可售/残次/仅退款不退货并按证据回转成本",
        "owner": "售后 / 财务",
    },
    "ad_fee": {
        "label": "广告费",
        "action": "复核广告投放与归因口径，按预算上限与停止线调整投入",
        "owner": "广告运营",
    },
    "product_cost": {
        "label": "商品成本",
        "action": "复核采购成本、供应商报价与运费分摊，核对历史汇率折算",
        "owner": "采购 / 供应链",
    },
}


@dataclass(frozen=True)
class SensitivityRow:
    factor: str
    label: str
    delta: Decimal
    before_contribution: Decimal
    after_contribution: Decimal
    change: Decimal
    rate_before_pct: Decimal | None
    rate_after_pct: Decimal | None
    responsibility_action: str
    action_owner: str


def run_sensitivity(
    *,
    price: object,
    discount: object = Decimal("0"),
    refund: object = Decimal("0"),
    product_cost: object,
    platform_fee: object,
    fulfillment_fee: object,
    ad_fee: object,
    delta: object = Decimal("50"),
) -> tuple[SensitivityRow, ...]:
    """对退款、广告费、商品成本逐个做单因素 +delta 敏感性对比。"""
    base_args: dict[str, object] = {
        "price": price,
        "discount": discount,
        "refund": refund,
        "product_cost": product_cost,
        "platform_fee": platform_fee,
        "fulfillment_fee": fulfillment_fee,
        "ad_fee": ad_fee,
    }
    base = build_profit_bridge(**base_args)  # type: ignore[arg-type]
    if base.contribution_profit is None or base.status != "OK":
        raise DataMissingError(base.note or "利润桥基准不完整，无法做敏感性分析")
    delta_dec = to_decimal(delta)
    rows: list[SensitivityRow] = []
    for factor, meta in _FACTOR_META.items():
        changed = dict(base_args)
        changed[factor] = to_decimal(base_args[factor]) + delta_dec
        after = build_profit_bridge(**changed)  # type: ignore[arg-type]
        if after.contribution_profit is None:
            raise DataMissingError(after.note or f"{meta['label']} 变动后无法计算贡献利润")
        rows.append(
            SensitivityRow(
                factor=factor,
                label=meta["label"],
                delta=delta_dec,
                before_contribution=base.contribution_profit,
                after_contribution=after.contribution_profit,
                change=quantize_cent(after.contribution_profit - base.contribution_profit),
                rate_before_pct=base.contribution_rate_pct,
                rate_after_pct=after.contribution_rate_pct,
                responsibility_action=meta["action"],
                action_owner=meta["owner"],
            )
        )
    return tuple(rows)


__all__ = [
    "FX_DIRECTION",
    "FxConversion",
    "OrderFxEvidence",
    "OrderFxResolution",
    "ProfitBridge",
    "SensitivityRow",
    "SkuAggregation",
    "SkuContribution",
    "aggregate_sku_contribution",
    "build_profit_bridge",
    "convert_cny_to_usd",
    "format_percent",
    "resolve_order_fx",
    "run_sensitivity",
]
