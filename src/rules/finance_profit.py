"""财务对账 Agent · 四类口径、扣费范围表、真实数据利润桥与报表口径穿透（FR-042~047、FR-053）。

口径来源：`docs/03_profit_recon_erp_mapping.md`（利润与对账 · ERP 接口字段映射）与规格 §8.3。

核心口径：
- 四类口径：订单额（gross）、净实收（收款 − 已退款）、贡献利润、结算额（平台应付/实付）；
- 真实数据 `economics.fee_cents` 是「平台费 + 履约费」合并值 → 扣费范围表标「已扣（合并）」；
- 广告费是店铺/活动级，不摊入单订单 → 扣费范围表标「未扣」，贡献利润为「广告前」口径；
- 商品成本：`cogs_cny_cents`（CNY）÷ `fx_cny_per_usd`（方向固定 1 USD = rate CNY）；
  缺汇率 / 汇率无效 / 历史汇率证据 missing → 该单停止折算，不使用当前或未来汇率配置、不默认按 1；
- 缺 `economics.gross_cents` 等必要字段、成本为 0 且毛额 > 0（疑似未录入）、待付款 → 不纳入贡献利润合计，不按 0 当作完整利润；
- 金额精度（FR-045）：单行展示按分舍入；汇总先累加高精度（成本 CNY ÷ 汇率不先舍入）再按分舍入，
  避免逐单先舍入导致与 ERP `/sales-report` 出现分位偏差（实测 TEE-RD-XL 周：逐单舍入 274.08 vs 报表 274.12）；
- 退款单（refund_cents > 0 或已退款）按经济快照计入利润桥（净销售 = gross − refund）；
  在结算对账中另从主对账分流单独核对（见 settlement_recon.py）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from src.domain.money import percent, quantize_cent
from src.rules.profit import SensitivityRow, build_profit_bridge

CALIBER_VERSION = "fin-caliber-2026.12"

_CENTS = Decimal("100")
_ZERO = Decimal("0")


# ------------------------------------------------------------------ 基础解析
def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _cents_to_amount(value: object) -> Decimal | None:
    """整分 → 原币金额（Decimal，两位小数）；None / 空串 / 非整数 → None（不按 0）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, int):
            dec = Decimal(value)
        elif isinstance(value, Decimal):
            dec = value
        else:
            text = str(value).strip()
            if not text:
                return None
            dec = Decimal(text)
        if dec != dec.to_integral_value():
            return None
    except (InvalidOperation, ValueError):
        return None
    return (dec / _CENTS).quantize(Decimal("0.01"))


def optional_decimal(value: object) -> Decimal | None:
    """字符串/数值 → Decimal；None / 空串 / 非法 → None（保留未知）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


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


# ------------------------------------------------------------------ 四类口径 & 扣费范围表
@dataclass(frozen=True)
class CaliberDefinition:
    code: str
    name: str
    definition: str
    evidence_source: str
    boundary: str


CALIBER_DEFINITIONS: tuple[CaliberDefinition, ...] = (
    CaliberDefinition(
        "order_amount",
        "订单额（标价销售额 / GMV）",
        "订单标价合计（gross_cents；已含折扣后的商品交易规模，按原币种计）",
        "sales-orders.economics.gross_cents（真实口径）；课堂口径为标价销售",
        "只反映交易规模，不等同净实收、贡献利润或银行到账",
    ),
    CaliberDefinition(
        "net_receipt",
        "净实收",
        "收款 − 已退款（课堂口径）；真实数据中「净销售 = gross − refund」与「结算额 = gross − fee − refund」须注明口径",
        "sales-orders.economics.gross_cents / refund_cents / fee_cents；应收 due_amount 仅作毛应收参照",
        "不等同银行到账；是否收款以收款凭证与应收核验为准",
    ),
    CaliberDefinition(
        "contribution_profit",
        "贡献利润",
        "净销售 − 商品成本 − 平台费 − 履约费 − 广告费；真实数据按线上口径「净结算 − 按订单保存汇率折算的售出成本」",
        "sales-orders.economics + exchange-rates/history（按单保存汇率）",
        "未扣广告、头程与管理费时为「广告前贡献利润」，不得当作完整净利润；未知项不按 0",
    ),
    CaliberDefinition(
        "settlement",
        "结算额",
        "gross_cents − fee_cents − refund_cents（平台应付/实付口径；恒等式 settlement = gross − fee − refund 仅作数据自检）",
        "sales-orders.economics.settlement_cents",
        "结算额相符或应收记录对平，不等于客户已付款、平台已完成结算或资金已到账",
    ),
)


@dataclass(frozen=True)
class FeeScopeItem:
    item: str
    status: str  # 已扣 / 已扣（合并） / 未扣 / 未知
    amount: Decimal | None
    evidence_source: str
    note: str


def build_classroom_fee_scope(bridge: Any) -> tuple[FeeScopeItem, ...]:
    """课堂基准利润桥的扣费范围表（平台费 / 履约费拆开两行）。"""
    refund_status = "已扣" if (bridge.refund or 0) > 0 else "未扣"
    ad_status = "已扣" if (bridge.ad_fee or 0) > 0 else "未扣"
    return (
        FeeScopeItem("商品成本", "已扣", bridge.product_cost, "利润桥输入（CNY ÷ 历史汇率折算 USD）", "缺失时利润桥为 INCOMPLETE，不按 0"),
        FeeScopeItem("平台费", "已扣", bridge.platform_fee, "利润桥输入（课堂口径拆开）", "课堂基准 120；真实数据与履约费合并为 fee_cents"),
        FeeScopeItem("履约费", "已扣", bridge.fulfillment_fee, "利润桥输入（课堂口径拆开）", "课堂基准 80；真实数据与平台费合并为 fee_cents"),
        FeeScopeItem("退款", refund_status, bridge.refund, "利润桥输入", "退款不自动冲回已核定商品成本（FR-052）"),
        FeeScopeItem("广告费", ad_status, bridge.ad_fee, "利润桥输入", "课堂基准 150；真实数据为店铺/活动级，不摊入单订单"),
        FeeScopeItem("头程与管理费", "未知", None, "课堂口径未提供", "未纳入当前口径，不得当作 0；完整净利润需另行补齐"),
    )


def _order_fee_scope(
    *,
    cogs_usd: Decimal | None,
    fee: Decimal | None,
    refund: Decimal | None,
) -> tuple[FeeScopeItem, ...]:
    refund_amount = refund if refund is not None else None
    if refund_amount is None:
        refund_status = "未知"
    elif refund_amount > 0:
        refund_status = "已扣"
    else:
        refund_status = "未扣"
    cost_note = "CNY 成本按订单保存汇率折算为 USD（展示按分舍入，汇总按高精度累加）"
    if refund_amount is not None and refund_amount > 0:
        cost_note = "退款单成本按经济快照记录（cogs=0 为快照值）；退款不自动冲回已核定成本，需检验/库存处置证据（FR-052）"
    return (
        FeeScopeItem(
            "商品成本（COGS）",
            "已扣" if cogs_usd is not None else "未知",
            cogs_usd,
            "economics.cogs_cny_cents ÷ fx_cny_per_usd",
            cost_note,
        ),
        FeeScopeItem(
            "平台费 + 履约费",
            "已扣（合并）" if fee is not None else "未知",
            fee,
            "economics.fee_cents",
            "fee_cents 为平台费 + 履约费合并值，未拆分，不能分别归因",
        ),
        FeeScopeItem(
            "退款",
            refund_status,
            refund_amount,
            "economics.refund_cents",
            "退款单在结算对账中分流单独核对；退款不自动冲回已核定商品成本（FR-052）"
            if refund_status == "已扣"
            else "本单无退款",
        ),
        FeeScopeItem(
            "广告费",
            "未扣",
            None,
            "ad_traffic（店铺/活动级）",
            "广告费按店铺/活动记账，不摊入单订单；贡献利润为广告前口径，不代表没有广告费",
        ),
        FeeScopeItem(
            "头程与管理费",
            "未知",
            None,
            "ERP 经济快照未提供",
            "未纳入当前口径，不得当作 0；完整净利润需另行补齐",
        ),
    )


# ------------------------------------------------------------------ 订单经济快照 → 利润桥
@dataclass(frozen=True)
class OrderEconomicsResult:
    order_sn: str
    record_id: str | None
    order_time: str | None
    currency: str
    order_status: str | None
    payment_status: str | None
    refund_status: str | None
    status: str  # OK | REFUND | CANCELLED | UNPAID | MISSING_ECONOMICS | COST_MISSING | FX_STOPPED
    stop_code: str | None
    note: str | None
    gross: Decimal | None
    refund: Decimal | None
    fee: Decimal | None
    settlement: Decimal | None
    cogs_cny: Decimal | None
    fx_rate: Decimal | None
    fx_date: str | None
    fx_source: str | None
    fx_evidence_status: str | None
    cogs_usd: Decimal | None  # 高精度：cogs_cny ÷ fx（不先舍入）
    net_sales: Decimal | None
    contribution_profit: Decimal | None  # 高精度：net_sales − fee − cogs_usd
    contribution_rate_pct: Decimal | None
    settlement_identity_ok: bool | None
    settlement_identity_diff: Decimal | None
    fee_scope: tuple[FeeScopeItem, ...]
    missing_fields: tuple[str, ...] = ()

    @property
    def cogs_usd_display(self) -> Decimal | None:
        return quantize_cent(self.cogs_usd) if self.cogs_usd is not None else None

    @property
    def contribution_display(self) -> Decimal | None:
        return quantize_cent(self.contribution_profit) if self.contribution_profit is not None else None

    @property
    def included(self) -> bool:
        """是否纳入利润桥合计：OK 或 REFUND（且已算得贡献利润）。"""
        return self.status in {"OK", "REFUND"} and self.contribution_profit is not None


_REQUIRED_ECON_FIELDS = (
    "gross_cents",
    "refund_cents",
    "fee_cents",
    "settlement_cents",
    "cogs_cny_cents",
)


def _empty_result(order: Mapping[str, Any], **overrides: Any) -> OrderEconomicsResult:
    base: dict[str, Any] = {
        "order_sn": str(order.get("order_sn") or ""),
        "record_id": _text(order.get("id")),
        "order_time": _text(order.get("order_time")),
        "currency": (str(order.get("currency") or "UNKNOWN").strip().upper() or "UNKNOWN"),
        "order_status": _text(order.get("status_text")),
        "payment_status": _text(order.get("payment_status")),
        "refund_status": _text(order.get("refund_status")),
        "status": "MISSING_ECONOMICS",
        "stop_code": "missing_economics",
        "note": None,
        "gross": None,
        "refund": None,
        "fee": None,
        "settlement": None,
        "cogs_cny": None,
        "fx_rate": None,
        "fx_date": None,
        "fx_source": None,
        "fx_evidence_status": None,
        "cogs_usd": None,
        "net_sales": None,
        "contribution_profit": None,
        "contribution_rate_pct": None,
        "settlement_identity_ok": None,
        "settlement_identity_diff": None,
        "fee_scope": (),
        "missing_fields": (),
    }
    base.update(overrides)
    return OrderEconomicsResult(**base)


def _fx_resolution(
    *,
    currency: str,
    econ_fx: object,
    order_time: str | None,
    fx_history: Mapping[str, Any] | None,
) -> tuple[bool, str | None, str | None, Decimal | None, str | None, str | None, str | None, str | None]:
    """返回 (ok, stop_code, note, fx_rate, fx_date, fx_source, fx_evidence_status, extra_note)。"""
    if currency != "USD":
        return (
            False, "unsupported_currency",
            f"订单币种 {currency} 非 USD：经济快照仅提供 1 USD = rate CNY，不能直接用于成本折算（待补对应币对历史汇率）",
            None, None, None, None, None,
        )
    extra: list[str] = []
    hist_status: str | None = None
    fx_date: str | None = None
    fx_source = "order_economics"
    hist_rate_dec: Decimal | None = None
    if fx_history is not None:
        hist_status = _text(fx_history.get("evidence_status"))
        base_ccy = (_text(fx_history.get("base_currency")) or "").upper()
        quote_ccy = (_text(fx_history.get("quote_currency")) or "").upper()
        if base_ccy and quote_ccy and (base_ccy != "USD" or quote_ccy != "CNY"):
            return (
                False, "invalid_fx_direction",
                f"历史汇率方向必须为 1 USD = rate CNY，实际为 {base_ccy}/{quote_ccy}",
                None, None, fx_source, hist_status, None,
            )
        hist_rate_dec = optional_decimal(fx_history.get("rate"))
        if (hist_status or "").lower() == "missing" or hist_rate_dec is None:
            return (
                False, "missing_fx_evidence",
                "历史汇率证据缺失（/exchange-rates/history evidence_status=missing 或 rate 为空）：缺汇率即停，不用当前/未来配置回填，不默认按 1",
                None, _normalize_date_text(fx_history.get("date")), fx_source, hist_status, None,
            )
        fx_date = _normalize_date_text(fx_history.get("date"))
        fx_source = _text(fx_history.get("source")) or fx_source
        econ_fx_dec = optional_decimal(econ_fx)
        if econ_fx_dec is not None and hist_rate_dec != econ_fx_dec:
            extra.append(
                f"历史汇率记录 rate={hist_rate_dec} 与 economics.fx_cny_per_usd={econ_fx_dec} 不一致：按订单经济快照折算并标注待核对"
            )
    else:
        fx_date = _normalize_date_text((order_time or "")[:10])

    fx_rate = optional_decimal(econ_fx)
    if (fx_rate is None or fx_rate <= 0) and hist_rate_dec is not None and hist_rate_dec > 0:
        fx_rate = hist_rate_dec
        extra.append(f"economics.fx_cny_per_usd 缺失或无效：使用 /exchange-rates/history 保存汇率 {hist_rate_dec}（来源 {fx_source}）")
    if fx_rate is None or fx_rate <= 0:
        return (
            False, "missing_fx_rate",
            "缺订单保存汇率 fx_cny_per_usd 或汇率无效（≤ 0）：停止折算，不使用 /exchange-rates 当前/未来配置，不默认按 1",
            None, fx_date, fx_source, hist_status, "；".join(extra) or None,
        )
    return True, None, None, fx_rate, fx_date, fx_source, hist_status, "；".join(extra) or None


def evaluate_order_economics(
    order: Mapping[str, Any],
    *,
    fx_history: Mapping[str, Any] | None = None,
) -> OrderEconomicsResult:
    """单订单经济快照 → 利润桥结果（纯规则，无副作用）。"""
    econ = order.get("economics")
    if not isinstance(econ, Mapping):
        return _empty_result(
            order,
            note="缺 economics 经济快照：不能按完整经济口径计算，不按 0 成本；需补齐该单毛额/费用/成本/汇率",
        )

    parsed = {name: econ.get(name) for name in _REQUIRED_ECON_FIELDS}
    missing = tuple(name for name, value in parsed.items() if value is None or (isinstance(value, str) and not value.strip()))
    gross = _cents_to_amount(parsed.get("gross_cents"))
    refund = _cents_to_amount(parsed.get("refund_cents"))
    fee = _cents_to_amount(parsed.get("fee_cents"))
    settlement = _cents_to_amount(parsed.get("settlement_cents"))
    cogs_cny = _cents_to_amount(parsed.get("cogs_cny_cents"))
    if missing or None in (gross, refund, fee, settlement, cogs_cny):
        bad = missing or tuple(
            name for name, val in (
                ("gross_cents", gross), ("refund_cents", refund), ("fee_cents", fee),
                ("settlement_cents", settlement), ("cogs_cny_cents", cogs_cny),
            ) if val is None
        )
        return _empty_result(
            order,
            stop_code="missing_economics_fields",
            missing_fields=bad,
            note=f"经济快照字段缺失或非整分：{', '.join(bad)}；不能按完整经济口径计算，不按 0 成本",
        )

    assert gross is not None and refund is not None and fee is not None and settlement is not None and cogs_cny is not None
    currency = (str(order.get("currency") or "UNKNOWN").strip().upper() or "UNKNOWN")
    status_raw = _text(order.get("status_text")) or ""
    payment_status = _text(order.get("payment_status"))
    refund_status = _text(order.get("refund_status"))
    is_cancelled = "取消" in status_raw
    is_refund = refund > 0 or "退款" in status_raw or "退款" in (refund_status or "")
    is_unpaid = (not is_refund) and ("待付款" in status_raw or payment_status == "待支付")

    net_sales = quantize_cent(gross - refund)
    identity_expected = quantize_cent(gross - fee - refund)
    identity_ok = settlement == identity_expected
    identity_diff = quantize_cent(settlement - identity_expected)
    notes: list[str] = []
    if not identity_ok:
        notes.append(
            f"结算恒等式不符（数据自检）：settlement={settlement} ≠ gross−fee−refund={identity_expected}（差 {identity_diff}）"
        )

    requires_fx = cogs_cny > 0
    fx_ok, fx_stop, fx_stop_note, fx_rate, fx_date, fx_source, fx_hist_status, fx_extra = _fx_resolution(
        currency=currency,
        econ_fx=econ.get("fx_cny_per_usd"),
        order_time=_text(order.get("order_time")),
        fx_history=fx_history,
    )
    if fx_extra:
        notes.append(fx_extra)

    base_values: dict[str, Any] = {
        "gross": gross,
        "refund": refund,
        "fee": fee,
        "settlement": settlement,
        "cogs_cny": cogs_cny,
        "net_sales": net_sales,
        "settlement_identity_ok": identity_ok,
        "settlement_identity_diff": identity_diff,
        "fx_rate": fx_rate,
        "fx_date": fx_date,
        "fx_source": fx_source,
        "fx_evidence_status": fx_hist_status,
    }

    # 1) 已取消：收入不确认，不纳入利润桥
    if is_cancelled:
        return _empty_result(
            order,
            status="CANCELLED",
            stop_code="order_cancelled",
            note="；".join(["已取消订单：收入不确认，不纳入贡献利润合计", *notes]),
            fee_scope=_order_fee_scope(cogs_usd=None, fee=fee, refund=refund),
            **base_values,
        )

    # 2) 退款单：按经济快照计入利润桥（净销售 = gross − refund），需汇率时校验汇率
    if is_refund:
        if requires_fx and not fx_ok:
            return _empty_result(
                order,
                status="FX_STOPPED",
                stop_code=fx_stop,
                note="；".join([f"退款单成本折算停止：{fx_stop_note}", *notes]),
                fee_scope=_order_fee_scope(cogs_usd=None, fee=fee, refund=refund),
                **base_values,
            )
        cogs_usd = (cogs_cny / fx_rate) if (requires_fx and fx_rate is not None) else _ZERO
        contribution = net_sales - fee - cogs_usd
        rate = percent(contribution, net_sales) if net_sales > 0 else None
        return _empty_result(
            order,
            status="REFUND",
            stop_code=None,
            note="；".join([
                "退款单：按经济快照计入利润桥（净销售 = gross − refund）；结算对账中单独分流核对；退款不自动冲回已核定成本（FR-052）",
                *notes,
            ]),
            cogs_usd=cogs_usd,
            contribution_profit=contribution,
            contribution_rate_pct=rate,
            fee_scope=_order_fee_scope(cogs_usd=cogs_usd, fee=fee, refund=refund),
            **base_values,
        )

    # 3) 待付款：未确认收款，不纳入贡献利润
    if is_unpaid:
        return _empty_result(
            order,
            status="UNPAID",
            stop_code="order_unpaid",
            note="；".join(["待付款订单：未确认收款，不纳入贡献利润合计；应收记录需结合支付状态核对", *notes]),
            fee_scope=_order_fee_scope(cogs_usd=None, fee=fee, refund=refund),
            **base_values,
        )

    # 4) 成本为 0 且毛额 > 0：疑似未录入，不按 0 成本当作完整利润
    if cogs_cny == 0 and gross > 0:
        return _empty_result(
            order,
            status="COST_MISSING",
            stop_code="missing_cost",
            note="；".join([
                "cogs_cny_cents=0 且订单毛额 > 0（疑似未录入成本）：不按 0 成本当作完整利润，需补齐成本后重算",
                *notes,
            ]),
            fee_scope=_order_fee_scope(cogs_usd=None, fee=fee, refund=refund),
            **base_values,
        )

    # 5) 需要汇率时校验；缺汇率/方向错误/历史证据 missing → 停止该单
    if requires_fx and not fx_ok:
        return _empty_result(
            order,
            status="FX_STOPPED",
            stop_code=fx_stop,
            note="；".join([fx_stop_note or "缺汇率：停止折算", *notes]),
            fee_scope=_order_fee_scope(cogs_usd=None, fee=fee, refund=refund),
            **base_values,
        )

    cogs_usd = (cogs_cny / fx_rate) if (requires_fx and fx_rate is not None) else _ZERO
    contribution = net_sales - fee - cogs_usd
    rate = percent(contribution, net_sales) if net_sales > 0 else None
    if net_sales <= 0:
        notes.append("净销售 ≤ 0：不输出贡献率（返回 null）")
    return _empty_result(
        order,
        status="OK",
        stop_code=None,
        note="；".join(notes) or None,
        cogs_usd=cogs_usd,
        contribution_profit=contribution,
        contribution_rate_pct=rate,
        fee_scope=_order_fee_scope(cogs_usd=cogs_usd, fee=fee, refund=refund),
        **base_values,
    )


# ------------------------------------------------------------------ SKU 聚合
_EXCLUDED_LABELS: dict[str, str] = {
    "CANCELLED": "已取消",
    "UNPAID": "待付款",
    "MISSING_ECONOMICS": "缺经济快照",
    "COST_MISSING": "成本疑似未录入",
    "FX_STOPPED": "缺汇率停止",
}


@dataclass(frozen=True)
class ProfitSummary:
    currency: str | None
    status: str  # OK | RATE_UNDEFINED | NO_DATA | MIXED_CURRENCY
    total_orders: int
    included_orders: int
    included_refund_orders: int
    gross: Decimal | None
    refund: Decimal | None
    fee: Decimal | None
    settlement: Decimal | None
    cogs_usd: Decimal | None
    net_sales: Decimal | None
    contribution_profit: Decimal | None
    contribution_rate_pct: Decimal | None
    row_mean_rate_pct: Decimal | None
    excluded_counts: dict[str, int]
    notes: tuple[str, ...]


def _sum_decimals(values: Sequence[Decimal | None]) -> Decimal:
    total = _ZERO
    for value in values:
        if value is not None:
            total += value
    return total


def summarize_profit(orders: Sequence[OrderEconomicsResult]) -> ProfitSummary:
    """SKU 利润汇总：先汇总金额再算比率（禁止行均值）；高精度累加后按分舍入（FR-045/046）。"""
    total = len(orders)
    excluded_counts: dict[str, int] = {}
    for r in orders:
        if not r.included:
            excluded_counts[r.status] = excluded_counts.get(r.status, 0) + 1
    included = [r for r in orders if r.included]

    if not included:
        reasons = "、".join(f"{_EXCLUDED_LABELS.get(k, k)} {v} 单" for k, v in excluded_counts.items()) or "无订单"
        return ProfitSummary(
            currency=None, status="NO_DATA", total_orders=total, included_orders=0, included_refund_orders=0,
            gross=None, refund=None, fee=None, settlement=None, cogs_usd=None, net_sales=None,
            contribution_profit=None, contribution_rate_pct=None, row_mean_rate_pct=None,
            excluded_counts=excluded_counts,
            notes=(f"无可纳入利润桥的订单（{reasons}）；不输出 0 或 0%",),
        )

    currencies = sorted({r.currency for r in included})
    if len(currencies) > 1:
        return ProfitSummary(
            currency=None, status="MIXED_CURRENCY", total_orders=total, included_orders=len(included),
            included_refund_orders=sum(1 for r in included if r.status == "REFUND"),
            gross=None, refund=None, fee=None, settlement=None, cogs_usd=None, net_sales=None,
            contribution_profit=None, contribution_rate_pct=None, row_mean_rate_pct=None,
            excluded_counts=excluded_counts,
            notes=(f"不同币种不可合并：{', '.join(currencies)}；请按币种分组后分别核算",),
        )

    gross_raw = _sum_decimals([r.gross for r in included])
    refund_raw = _sum_decimals([r.refund for r in included])
    fee_raw = _sum_decimals([r.fee for r in included])
    settlement_raw = _sum_decimals([r.settlement for r in included])
    cogs_raw = _sum_decimals([r.cogs_usd for r in included])
    net_raw = _sum_decimals([r.net_sales for r in included])
    contribution_raw = _sum_decimals([r.contribution_profit for r in included])

    rates = [r.contribution_rate_pct for r in included if r.contribution_rate_pct is not None]
    row_mean = (
        (sum(rates, _ZERO) / Decimal(len(rates))).quantize(Decimal("0.01")) if rates else None
    )
    notes: list[str] = [
        "金额展示按分舍入；汇总先累加高精度（成本 CNY ÷ 汇率不逐单舍入）再按分舍入（FR-045）",
        "平台费 + 履约费为 economics.fee_cents 合并值；广告费为店铺/活动级未分摊 → 贡献利润为广告前口径",
    ]
    if excluded_counts:
        notes.append(
            "未纳入合计：" + "、".join(f"{_EXCLUDED_LABELS.get(k, k)} {v} 单" for k, v in excluded_counts.items())
        )
    if included_refund := sum(1 for r in included if r.status == "REFUND"):
        notes.append(f"含退款单 {included_refund} 单：按经济快照 refund_cents 计入净销售（成本回转以快照/检验记录为准，不自动冲回）")

    if net_raw <= 0:
        return ProfitSummary(
            currency=currencies[0], status="RATE_UNDEFINED", total_orders=total, included_orders=len(included),
            included_refund_orders=included_refund,
            gross=quantize_cent(gross_raw), refund=quantize_cent(refund_raw), fee=quantize_cent(fee_raw),
            settlement=quantize_cent(settlement_raw), cogs_usd=quantize_cent(cogs_raw),
            net_sales=quantize_cent(net_raw), contribution_profit=quantize_cent(contribution_raw),
            contribution_rate_pct=None, row_mean_rate_pct=row_mean,
            excluded_counts=excluded_counts,
            notes=tuple([*notes, "净销售 ≤ 0：不输出贡献率（返回 null）"]),
        )

    rate_pct = percent(contribution_raw, net_raw)
    return ProfitSummary(
        currency=currencies[0], status="OK", total_orders=total, included_orders=len(included),
        included_refund_orders=included_refund,
        gross=quantize_cent(gross_raw), refund=quantize_cent(refund_raw), fee=quantize_cent(fee_raw),
        settlement=quantize_cent(settlement_raw), cogs_usd=quantize_cent(cogs_raw),
        net_sales=quantize_cent(net_raw), contribution_profit=quantize_cent(contribution_raw),
        contribution_rate_pct=rate_pct, row_mean_rate_pct=row_mean,
        excluded_counts=excluded_counts, notes=tuple(notes),
    )


def build_summary_fee_scope(summary: ProfitSummary) -> tuple[FeeScopeItem, ...]:
    """汇总口径的扣费范围表（每张「贡献利润」数字旁必须可查已扣/未扣/未知）。"""
    if summary.status in ("NO_DATA", "MIXED_CURRENCY"):
        return ()
    refund = summary.refund
    refund_status = "未知" if refund is None else ("已扣" if refund > 0 else "未扣")
    return (
        FeeScopeItem(
            "商品成本（COGS）", "已扣" if summary.cogs_usd is not None else "未知", summary.cogs_usd,
            "economics.cogs_cny_cents ÷ 订单保存汇率（高精度累加后舍入）",
            "缺成本或成本疑似未录入的订单不纳入合计（不按 0）",
        ),
        FeeScopeItem(
            "平台费 + 履约费", "已扣（合并）" if summary.fee is not None else "未知", summary.fee,
            "economics.fee_cents", "平台费 + 履约费合并值，未拆分",
        ),
        FeeScopeItem("退款", refund_status, refund, "economics.refund_cents", "退款单计入净销售扣减；不自动冲回已核定成本"),
        FeeScopeItem("广告费", "未扣", None, "ad_traffic（店铺/活动级）", "不摊入单 SKU 订单；贡献利润为广告前口径，不代表没有广告费"),
        FeeScopeItem("头程与管理费", "未知", None, "ERP 经济快照未提供", "未纳入当前口径，不得当作 0；完整净利润需另行补齐"),
    )


# ------------------------------------------------------------------ 敏感性（FR-053）
_SENS_FACTORS: tuple[tuple[str, str, str, str], ...] = (
    ("refund", "退款", "核查退款原因与售后工单；退款不自动冲回商品成本（FR-052）", "售后 / 财务"),
    ("ad_fee", "广告费", "复核广告投放与归因口径（当前为店铺级未分摊；此处仅演示单因素敏感度）", "广告运营"),
    ("product_cost", "商品成本", "复核采购成本、供应商报价与运费分摊，核对历史汇率折算", "采购 / 供应链"),
)


@dataclass(frozen=True)
class ProfitSensitivity:
    status: str  # OK | UNAVAILABLE
    delta: Decimal
    rows: tuple[SensitivityRow, ...]
    note: str | None


def sensitivity_from_summary(summary: ProfitSummary, *, delta: object = "50") -> ProfitSensitivity:
    """基于 SKU 汇总基准的单因素敏感性（每次只改一个因素 +delta，其余不变）。"""
    try:
        delta_dec = Decimal(str(delta).strip())
    except (InvalidOperation, ValueError):
        return ProfitSensitivity("UNAVAILABLE", _ZERO, (), f"变动量非法：{delta!r}")
    if summary.status not in ("OK", "RATE_UNDEFINED") or summary.contribution_profit is None or summary.net_sales is None:
        return ProfitSensitivity("UNAVAILABLE", delta_dec, (), "利润桥汇总不可用（无纳入订单或币种不一致），不做敏感性分析")
    if delta_dec <= 0:
        return ProfitSensitivity("UNAVAILABLE", delta_dec, (), "变动量必须为正数")

    base = summary.contribution_profit
    net = summary.net_sales
    before_rate = summary.contribution_rate_pct
    rows: list[SensitivityRow] = []
    for factor, label, action, owner in _SENS_FACTORS:
        if factor == "refund":
            net_after = net - delta_dec
            after = base - delta_dec
            rate_after = percent(after, net_after) if net_after > 0 else None
        else:
            net_after = net
            after = base - delta_dec
            rate_after = percent(after, net) if net > 0 else None
        rows.append(
            SensitivityRow(
                factor=factor,
                label=label,
                delta=delta_dec,
                before_contribution=base,
                after_contribution=quantize_cent(after),
                change=quantize_cent(after - base),
                rate_before_pct=before_rate,
                rate_after_pct=rate_after,
                responsibility_action=action,
                action_owner=owner,
            )
        )
    note = "基准为 SKU 汇总（广告前贡献利润）；每次只改单一因素；广告 +delta 仅演示敏感度，不代表已发生广告费"
    return ProfitSensitivity("OK", delta_dec, tuple(rows), note)


# ------------------------------------------------------------------ 报表口径穿透（FR-047）
@dataclass(frozen=True)
class ReportCaliberComparison:
    status: str  # MATCH | DIFF | UNAVAILABLE
    scope_label: str
    report_source_count: int | None
    metrics: tuple[tuple[str, str, str], ...]
    missing_note: str | None
    report_net_settlement: Decimal | None
    report_fee: Decimal | None
    report_cogs_usd: Decimal | None
    report_contribution: Decimal | None
    computed_net_settlement: Decimal | None
    computed_fee: Decimal | None
    computed_cogs_usd: Decimal | None
    computed_contribution: Decimal | None
    delta_contribution: Decimal | None
    delta_cogs_usd: Decimal | None
    delta_fee: Decimal | None
    delta_net_settlement: Decimal | None
    excluded_from_comparison: dict[str, int]
    notes: tuple[str, ...]


def _parse_metric_number(text: object) -> Decimal | None:
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    cleaned = raw.replace(",", "").replace("$", "").replace("¥", "").replace("%", "").strip()
    neg = cleaned.startswith("(") and cleaned.endswith(")")
    if neg:
        cleaned = cleaned[1:-1]
    cleaned = cleaned.replace("USD", "").replace("CNY", "").strip()
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    return -value if neg else value


def compare_report_caliber(
    report_payload: Mapping[str, Any] | None,
    orders: Sequence[OrderEconomicsResult],
    summary: ProfitSummary | None = None,
) -> ReportCaliberComparison:
    """线上 `/sales-report?kind=profit`（展示值）与订单明细复算（线上口径）对比。"""
    computed_summary = summary if summary is not None else summarize_profit(orders)
    excluded = dict(computed_summary.excluded_counts)
    scope_label = "订单明细复算（线上口径：净结算 − 按订单保存汇率折算的售出成本；含退款单；未扣广告、头程与管理费）"
    base_notes: list[str] = [
        "线上口径：贡献利润 = 净结算（gross − fee − refund）− 售出成本（按订单保存汇率折算）；未扣广告、头程与管理费。",
        "课堂 / 管理口径另含折扣、平台费与履约费拆分、广告费；与线上口径不可直接对比。",
        "报表 metrics 为展示型字符串，解析仅用于口径对照；金额计算以订单 economics 明细为准。",
    ]
    if excluded:
        base_notes.append(
            "未纳入复算的订单："
            + "、".join(f"{_EXCLUDED_LABELS.get(k, k)} {v} 单" for k, v in excluded.items())
            + "；这些订单不得按 0 成本当作完整利润，报表「缺明细」应与此对应。"
        )

    metrics: list[tuple[str, str, str]] = []
    source_count: int | None = None
    missing_note: str | None = None
    report_values: dict[str, Decimal] = {}
    if isinstance(report_payload, Mapping):
        sc = report_payload.get("source_count")
        if isinstance(sc, int) and not isinstance(sc, bool):
            source_count = sc
        for row in report_payload.get("metrics") or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                label = str(row[0])
                value_text = str(row[1])
                note = str(row[2]) if len(row) >= 3 and row[2] is not None else ""
                metrics.append((label, value_text, note))
                number = _parse_metric_number(value_text)
                if number is None:
                    continue
                if "净结算" in label:
                    report_values["net_settlement"] = number
                elif "平台费用" in label or ("费用" in label and "履约" not in label and "平台" in label):
                    report_values["fee"] = number
                elif "售出成本" in label or "成本" in label:
                    report_values["cogs_usd"] = number
                elif "贡献利润" in label:
                    report_values["contribution"] = number
                if "缺明细" in note:
                    missing_note = note

    computed_available = computed_summary.status in ("OK", "RATE_UNDEFINED") and computed_summary.contribution_profit is not None
    if not isinstance(report_payload, Mapping) or not metrics or not report_values:
        return ReportCaliberComparison(
            status="UNAVAILABLE",
            scope_label=scope_label,
            report_source_count=source_count,
            metrics=tuple(metrics),
            missing_note=missing_note,
            report_net_settlement=report_values.get("net_settlement"),
            report_fee=report_values.get("fee"),
            report_cogs_usd=report_values.get("cogs_usd"),
            report_contribution=report_values.get("contribution"),
            computed_net_settlement=computed_summary.settlement if computed_available else None,
            computed_fee=computed_summary.fee if computed_available else None,
            computed_cogs_usd=computed_summary.cogs_usd if computed_available else None,
            computed_contribution=computed_summary.contribution_profit if computed_available else None,
            delta_contribution=None, delta_cogs_usd=None, delta_fee=None, delta_net_settlement=None,
            excluded_from_comparison=excluded,
            notes=tuple([*base_notes, "未取到可用报表（或报表 metrics 无法解析）：不做口径对比。"]),
        )

    comp_net = computed_summary.settlement if computed_available else None
    comp_fee = computed_summary.fee if computed_available else None
    comp_cogs = computed_summary.cogs_usd if computed_available else None
    comp_contribution = computed_summary.contribution_profit if computed_available else None
    rep_net = report_values.get("net_settlement")
    rep_fee = report_values.get("fee")
    rep_cogs = report_values.get("cogs_usd")
    rep_contrib = report_values.get("contribution")
    delta_contribution = quantize_cent(rep_contrib - comp_contribution) if (rep_contrib is not None and comp_contribution is not None) else None
    delta_cogs = quantize_cent(rep_cogs - comp_cogs) if (rep_cogs is not None and comp_cogs is not None) else None
    delta_fee = quantize_cent(rep_fee - comp_fee) if (rep_fee is not None and comp_fee is not None) else None
    delta_net = quantize_cent(rep_net - comp_net) if (rep_net is not None and comp_net is not None) else None

    if not computed_available:
        status = "UNAVAILABLE"
        notes = [*base_notes, "订单明细复算不可用（无可纳入订单或币种不一致）：不做口径对比。"]
    else:
        deltas = [d for d in (delta_contribution, delta_cogs, delta_fee, delta_net) if d is not None]
        status = "MATCH" if deltas and all(abs(d) <= Decimal("0.01") for d in deltas) else "DIFF"
        notes = list(base_notes)
        if missing_note:
            notes.append(f"报表备注：{missing_note}")
        if status == "MATCH":
            notes.append(
                "复算一致：订单明细复算与报表四项指标均在 0.01 以内（成本按高精度累加后舍入；逐单先舍入可能与报表出现分位差）。"
            )
        else:
            notes.append(
                f"存在未解释差异（贡献利润差 {delta_contribution}、售出成本差 {delta_cogs}、费用差 {delta_fee}、净结算差 {delta_net}）："
                "待核对（可能原因：报表与明细取数时点不同、报表未排除订单、口径或舍入差异）；不认定平台错误。"
            )
    return ReportCaliberComparison(
        status=status,
        scope_label=scope_label,
        report_source_count=source_count,
        metrics=tuple(metrics),
        missing_note=missing_note,
        report_net_settlement=rep_net,
        report_fee=rep_fee,
        report_cogs_usd=rep_cogs,
        report_contribution=rep_contrib,
        computed_net_settlement=comp_net,
        computed_fee=comp_fee,
        computed_cogs_usd=comp_cogs,
        computed_contribution=comp_contribution,
        delta_contribution=delta_contribution,
        delta_cogs_usd=delta_cogs,
        delta_fee=delta_fee,
        delta_net_settlement=delta_net,
        excluded_from_comparison=excluded,
        notes=tuple(notes),
    )


__all__ = [
    "CALIBER_DEFINITIONS",
    "CALIBER_VERSION",
    "CaliberDefinition",
    "FeeScopeItem",
    "OrderEconomicsResult",
    "ProfitSensitivity",
    "ProfitSummary",
    "ReportCaliberComparison",
    "build_classroom_fee_scope",
    "build_summary_fee_scope",
    "compare_report_caliber",
    "evaluate_order_economics",
    "optional_decimal",
    "sensitivity_from_summary",
    "summarize_profit",
]
