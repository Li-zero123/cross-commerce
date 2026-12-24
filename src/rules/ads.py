"""广告漏斗、加权聚合、归因/币种分组与预算上限（FR-057~FR-059、FR-063；§9.4）。

- CTR = Σ点击 ÷ Σ曝光；CVR = Σ归因订单 ÷ Σ点击；CPC = Σ花费 ÷ Σ点击；
- ACOS = Σ花费 ÷ Σ归因销售；ROAS = Σ归因销售 ÷ Σ花费；
- 分母为 0 返回 None（null），不写 0% 或无穷大；
- 先加金额再相除（金额以 `_cents` 整分为权威），禁止对各组 ACOS 取算术平均；
- 7 天 / 14 天归因分开，USD / CNY 不相加；窗口或币种缺失 → 阻断金额分析。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

from src.domain.errors import DataMissingError
from src.domain.money import cents_to_amount, percent, quantize_cent, ratio, to_decimal


@dataclass(frozen=True)
class AdFunnelMetrics:
    impressions: int
    clicks: int
    orders: int
    spend_cents: int
    attributed_sales_cents: int
    spend: Decimal
    attributed_sales: Decimal
    ctr_pct: Decimal | None
    cpc: Decimal | None
    cvr_pct: Decimal | None
    acos_pct: Decimal | None
    roas: Decimal | None


def _require_count(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数: {value!r}")
    if value < 0:
        raise ValueError(f"{name} 不能为负: {value}")
    return value


def funnel_metrics(
    *,
    impressions: int,
    clicks: int,
    orders: int,
    spend_cents: int,
    attributed_sales_cents: int,
) -> AdFunnelMetrics:
    """按漏斗计算五项派生指标；任何分母为 0 的指标返回 None。"""
    impressions = _require_count("impressions", impressions)
    clicks = _require_count("clicks", clicks)
    orders = _require_count("orders", orders)
    spend_cents = _require_count("spend_cents", spend_cents)
    sales_cents = _require_count("attributed_sales_cents", attributed_sales_cents)

    spend = cents_to_amount(spend_cents)
    sales = cents_to_amount(sales_cents)

    cpc_raw = ratio(spend, clicks)
    roas_raw = ratio(sales, spend)
    return AdFunnelMetrics(
        impressions=impressions,
        clicks=clicks,
        orders=orders,
        spend_cents=spend_cents,
        attributed_sales_cents=sales_cents,
        spend=spend,
        attributed_sales=sales,
        ctr_pct=percent(clicks, impressions),
        cpc=quantize_cent(cpc_raw) if cpc_raw is not None else None,
        cvr_pct=percent(orders, clicks),
        acos_pct=percent(spend, sales),
        roas=quantize_cent(roas_raw) if roas_raw is not None else None,
    )


@dataclass(frozen=True)
class AdDetailRow:
    impressions: int
    clicks: int
    orders: int
    spend_cents: int
    attributed_sales_cents: int
    currency: str | None = None
    attribution_window_days: int | None = None
    dimension: str | None = None
    campaign_id: int | None = None


@dataclass(frozen=True)
class BlockedAdRow:
    row_index: int
    reasons: tuple[str, ...]
    row: AdDetailRow


@dataclass(frozen=True)
class AdGroupMetrics:
    currency: str
    attribution_window_days: int
    row_count: int
    metrics: AdFunnelMetrics
    row_mean_acos_pct: Decimal | None
    row_mean_acos_complete: bool


@dataclass(frozen=True)
class AdAggregationResult:
    groups: tuple[AdGroupMetrics, ...]
    blocked: tuple[BlockedAdRow, ...]


def aggregate_ad_rows(rows: Sequence[AdDetailRow]) -> AdAggregationResult:
    """按币种 × 归因窗口分组后加权聚合；缺币种/窗口的行进入 blocked，绝不混算。"""
    blocked: list[BlockedAdRow] = []
    groups: dict[tuple[str, int], list[AdDetailRow]] = {}
    for idx, row in enumerate(rows):
        reasons: list[str] = []
        currency = (row.currency or "").strip().upper()
        if not currency:
            reasons.append("missing_currency")
        if row.attribution_window_days is None:
            reasons.append("missing_attribution_window")
        if reasons:
            blocked.append(BlockedAdRow(idx, tuple(reasons), row))
            continue
        groups.setdefault((currency, int(row.attribution_window_days)), []).append(row)

    result: list[AdGroupMetrics] = []
    for (currency, window), group_rows in sorted(groups.items()):
        impressions = sum(int(r.impressions) for r in group_rows)
        clicks = sum(int(r.clicks) for r in group_rows)
        orders = sum(int(r.orders) for r in group_rows)
        spend_cents = sum(int(r.spend_cents) for r in group_rows)
        sales_cents = sum(int(r.attributed_sales_cents) for r in group_rows)
        metrics = funnel_metrics(
            impressions=impressions,
            clicks=clicks,
            orders=orders,
            spend_cents=spend_cents,
            attributed_sales_cents=sales_cents,
        )
        row_acos = [
            percent(cents_to_amount(r.spend_cents), cents_to_amount(r.attributed_sales_cents))
            for r in group_rows
        ]
        defined = [v for v in row_acos if v is not None]
        row_mean = (
            (sum(defined, Decimal("0")) / Decimal(len(defined))).quantize(Decimal("0.01"))
            if defined
            else None
        )
        result.append(
            AdGroupMetrics(
                currency=currency,
                attribution_window_days=window,
                row_count=len(group_rows),
                metrics=metrics,
                row_mean_acos_pct=row_mean,
                row_mean_acos_complete=len(defined) == len(group_rows),
            )
        )
    return AdAggregationResult(groups=tuple(result), blocked=tuple(blocked))


@dataclass(frozen=True)
class AdBudgetCap:
    pre_ad_margin_rate_pct: Decimal
    attributed_sales: Decimal
    budget_cap: Decimal
    currency: str
    assumption: str


def budget_cap(
    *,
    pre_ad_margin_rate_pct: object | None,
    attributed_sales: object | None,
    currency: str = "USD",
) -> AdBudgetCap:
    """预算上限 = 广告前贡献率 × 归因销售（简化同口径假设）；缺输入即停。"""
    if pre_ad_margin_rate_pct is None or attributed_sales is None:
        raise DataMissingError("缺广告前贡献率或归因销售，停止估算预算上限")
    rate_pct = to_decimal(pre_ad_margin_rate_pct)
    sales = to_decimal(attributed_sales)
    cap = quantize_cent(sales * (rate_pct / Decimal("100")))
    return AdBudgetCap(
        pre_ad_margin_rate_pct=rate_pct,
        attributed_sales=sales,
        budget_cap=cap,
        currency=currency,
        assumption="简化同口径假设：广告前贡献率 × 归因销售；退款、归因与非广告销售差异会改变判断，非平台通用目标 ACOS",
    )
