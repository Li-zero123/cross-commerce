"""库存优化规则（只输出分析与建议，不执行任何库存动作）。

口径（对齐 docs/ERP接口契约补齐_9接口.md §3.9 与规格 §9.2 / §9.7）：
- 库存结构：按仓库拆解 账面 quantity / 可售 available（缺省回退 quantity）/ 预留 quantity−available /
  次品 defective / 其他不可用 unavailable_other / 不可用合计；按仓库名区分本地仓与 FBA 仓；
- 账龄分桶：`/inventory-aging` 的 bucket 枚举 0–30 / 31–60 / 61–90 / 91–180 / 181–365 / >365 / 待核对；
  `age_days=null` 或 bucket=待核对 表示库龄未知，必须单独列示，不计入滞销或新品判定；
- 滞销：已核实账龄 91 天及以上（91–180 / 181–365 / >365）的批次数量与资金占用（数量 × 单位成本）；
  缺单位成本时金额未知，不按 0 处理；
- 周转：可售天数 = 可售库存 ÷ 日均销量；年化周转 = 日均销量 × 365 ÷ 可售库存；
  分母 ≤ 0 或缺失时返回 None 并说明，不输出 ∞；
- 建议仅覆盖：补货评估（仅提示去自动补货核算）、清库/促销评估、调拨/补发 FBA 评估、账龄取证；
  全部 requires_human_confirmation=True、executable=False，不自动改价、不创建调拨/清仓单；
- 缺账龄/成本/销量/交期 → 标注未知 + 数据缺口清单，不臆造。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Sequence

from src.domain.money import quantize_cent, to_decimal

AGING_BUCKETS: tuple[str, ...] = ("0–30", "31–60", "61–90", "91–180", "181–365", ">365")
UNKNOWN_BUCKET = "待核对"
SLOW_BUCKETS = frozenset({"91–180", "181–365", ">365"})
CLEARANCE_BUCKETS = frozenset({"181–365", ">365"})
CLEARANCE_DAYS_OF_SUPPLY = Decimal("180")
FBA_KEYWORDS = ("fba", "亚马逊", "amazon")

_HUNDRED = Decimal("100")
_TWO = Decimal("0.01")


def is_fba_scope(warehouse_name: Any) -> bool:
    name = str(warehouse_name or "").lower()
    return any(k in name for k in FBA_KEYWORDS)


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _dec_or_none(value: Any) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return to_decimal(value)
    except (TypeError, ValueError):
        return None


def bucket_from_age(age_days: int) -> str:
    if age_days <= 30:
        return "0–30"
    if age_days <= 60:
        return "31–60"
    if age_days <= 90:
        return "61–90"
    if age_days <= 180:
        return "91–180"
    if age_days <= 365:
        return "181–365"
    return ">365"


def normalize_bucket(raw_bucket: Any, age_days: Any) -> tuple[str, bool]:
    """返回 (bucket, is_unknown)；库龄未知（待核对 / age_days 缺失）单列，不臆造天数。"""
    text = str(raw_bucket or "").strip().replace("-", "–")
    if text == UNKNOWN_BUCKET:
        return UNKNOWN_BUCKET, True
    age = _as_int(age_days)
    if age is None:
        return UNKNOWN_BUCKET, True
    if text in AGING_BUCKETS:
        return text, False
    return bucket_from_age(age), False


# ------------------------------------------------------------------ 库存结构
@dataclass(frozen=True)
class WarehouseStock:
    warehouse_name: str
    scope: str  # "local" | "fba"
    quantity: Decimal | None
    available: Decimal | None
    reserved: Decimal | None
    defective: Decimal | None
    unavailable_other: Decimal | None
    unavailable: Decimal | None  # 数据源未提供质量分类字段时为 None（不臆造 0）


@dataclass(frozen=True)
class InventoryStructure:
    rows: tuple[WarehouseStock, ...]
    sellable: Decimal | None
    local_sellable: Decimal | None
    fba_sellable: Decimal | None
    reserved: Decimal | None
    quantity: Decimal | None
    unavailable: Decimal | None
    data_gaps: tuple[str, ...]


def _has_quality_fields(rows: Sequence[Mapping[str, Any]]) -> bool:
    for row in rows:
        if row.get("defective") is not None or row.get("unavailable_other") is not None:
            return True
    return False


def analyze_structure(rows: Sequence[Mapping[str, Any]]) -> InventoryStructure:
    gaps: list[str] = []
    has_quality = _has_quality_fields(rows)
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("warehouse_name") or "未命名仓库")
        qty = _dec_or_none(row.get("quantity"))
        available = _dec_or_none(row.get("available"))
        sellable = available if available is not None else qty
        if sellable is None:
            gaps.append(f"库存行（{name}）缺少 quantity 与 available，未计入可售库存")
        g = groups.setdefault(
            name,
            {
                "quantity": Decimal("0"),
                "quantity_known": True,
                "sellable": Decimal("0"),
                "has_sellable": False,
                "reserved": Decimal("0"),
                "reserved_known": True,
                "defective": Decimal("0"),
                "other": Decimal("0"),
            },
        )
        if qty is None:
            g["quantity_known"] = False
        else:
            g["quantity"] += qty
        if sellable is None:
            g["reserved_known"] = False
        else:
            g["sellable"] += sellable
            g["has_sellable"] = True
        if qty is None or available is None:
            g["reserved_known"] = False
        else:
            g["reserved"] += to_decimal(qty) - to_decimal(available)
        g["defective"] += _dec_or_none(row.get("defective")) or Decimal("0")
        g["other"] += _dec_or_none(row.get("unavailable_other")) or Decimal("0")

    stock_rows: list[WarehouseStock] = []
    for name in sorted(groups):
        g = groups[name]
        defective = g["defective"] if has_quality else None
        other = g["other"] if has_quality else None
        stock_rows.append(
            WarehouseStock(
                warehouse_name=name,
                scope="fba" if is_fba_scope(name) else "local",
                quantity=g["quantity"] if g["quantity_known"] else None,
                available=g["sellable"] if g["has_sellable"] else None,
                reserved=g["reserved"] if g["reserved_known"] else None,
                defective=defective,
                unavailable_other=other,
                unavailable=(defective + other) if has_quality else None,
            )
        )
    if rows and not has_quality:
        gaps.append("库存行未提供次品/其他不可用字段（/inventory 无质量分类；可读 /stock/balances），不可用库存未知")

    def _scope_sum(scope: str) -> Decimal | None:
        scoped = [r for r in stock_rows if r.scope == scope and r.available is not None]
        if not scoped:
            return None
        return sum((r.available for r in scoped), Decimal("0"))

    all_available = [r.available for r in stock_rows if r.available is not None]
    sellable = sum(all_available, Decimal("0")) if all_available else None
    quantity_known = all(r.quantity is not None for r in stock_rows) and bool(stock_rows)
    reserved = (
        sum((r.reserved for r in stock_rows), Decimal("0"))
        if stock_rows and all(r.reserved is not None for r in stock_rows)
        else None
    )
    return InventoryStructure(
        rows=tuple(stock_rows),
        sellable=sellable,
        local_sellable=_scope_sum("local"),
        fba_sellable=_scope_sum("fba"),
        reserved=reserved,
        quantity=sum((r.quantity for r in stock_rows if r.quantity is not None), Decimal("0")) if quantity_known else None,
        unavailable=(
            sum((r.unavailable for r in stock_rows if r.unavailable is not None), Decimal("0"))
            if has_quality and stock_rows
            else None
        ),
        data_gaps=tuple(gaps),
    )


# ------------------------------------------------------------------ 账龄分桶
@dataclass(frozen=True)
class AgingBucketSummary:
    bucket: str
    batches: int
    quantity: Decimal
    available: Decimal
    share_pct: Decimal | None


@dataclass(frozen=True)
class AgingAnalysis:
    status: str  # "ok" | "empty" | "missing"
    buckets: tuple[AgingBucketSummary, ...]
    total_batches: int
    total_quantity: Decimal
    known_batches: int
    known_quantity: Decimal
    known_available: Decimal
    unknown_batches: int
    unknown_quantity: Decimal
    unknown_available: Decimal
    unknown_share_pct: Decimal | None
    unknown_reasons: tuple[str, ...]
    slow_moving_quantity: Decimal
    slow_moving_available: Decimal
    clearance_quantity: Decimal
    truncated: bool
    note: str


def analyze_aging(
    rows: Sequence[Mapping[str, Any]],
    *,
    available: bool = True,
    truncated: bool = False,
    inventory_sellable: Decimal | None = None,
) -> AgingAnalysis:
    empty = AgingAnalysis(
        status="missing",
        buckets=(),
        total_batches=0,
        total_quantity=Decimal("0"),
        known_batches=0,
        known_quantity=Decimal("0"),
        known_available=Decimal("0"),
        unknown_batches=0,
        unknown_quantity=Decimal("0"),
        unknown_available=Decimal("0"),
        unknown_share_pct=None,
        unknown_reasons=(),
        slow_moving_quantity=Decimal("0"),
        slow_moving_available=Decimal("0"),
        clearance_quantity=Decimal("0"),
        truncated=truncated,
        note="",
    )
    if not available:
        return replace(empty, note="未读取到库存账龄（/inventory-aging 不可用）")
    if not rows:
        if inventory_sellable is not None and inventory_sellable > 0:
            return replace(empty, note="存在可售库存但账龄批次为空，需核对 /inventory-aging 的 sku 过滤与批次数据")
        return replace(empty, status="empty", note="无可售库存批次，账龄为空")

    agg: dict[str, dict[str, Any]] = {}
    unknown_batches = 0
    unknown_quantity = Decimal("0")
    unknown_available = Decimal("0")
    total_batches = 0
    total_quantity = Decimal("0")
    reasons: list[str] = []
    for row in rows:
        qty = _dec_or_none(row.get("quantity"))
        avail = _dec_or_none(row.get("available"))
        qty_dec = qty if (qty is not None and qty > 0) else Decimal("0")
        avail_dec = avail if (avail is not None and avail > 0) else Decimal("0")
        bucket, is_unknown = normalize_bucket(row.get("bucket"), row.get("age_days"))
        total_batches += 1
        total_quantity += qty_dec
        if is_unknown:
            unknown_batches += 1
            unknown_quantity += qty_dec
            unknown_available += avail_dec
            batch_no = str(row.get("batch_no") or row.get("id") or "未编号批次")
            reason = str(row.get("reason") or "未注明原因").strip()
            reasons.append(f"{batch_no}: {reason}")
            continue
        entry = agg.setdefault(bucket, {"batches": 0, "quantity": Decimal("0"), "available": Decimal("0")})
        entry["batches"] += 1
        entry["quantity"] += qty_dec
        entry["available"] += avail_dec

    known_quantity = total_quantity - unknown_quantity
    known_available = sum((entry["available"] for entry in agg.values()), Decimal("0"))
    known_batches = total_batches - unknown_batches

    def _pct(part: Decimal, whole: Decimal) -> Decimal | None:
        if whole <= 0:
            return None
        return (part / whole * _HUNDRED).quantize(_TWO, rounding=ROUND_HALF_UP)

    buckets = tuple(
        AgingBucketSummary(
            bucket=bucket,
            batches=int(agg[bucket]["batches"]),
            quantity=agg[bucket]["quantity"],
            available=agg[bucket]["available"],
            share_pct=_pct(agg[bucket]["quantity"], known_quantity),
        )
        for bucket in AGING_BUCKETS
        if bucket in agg
    )
    slow_qty = sum((b.quantity for b in buckets if b.bucket in SLOW_BUCKETS), Decimal("0"))
    slow_available = sum((b.available for b in buckets if b.bucket in SLOW_BUCKETS), Decimal("0"))
    clearance_qty = sum((b.quantity for b in buckets if b.bucket in CLEARANCE_BUCKETS), Decimal("0"))
    note = ""
    if unknown_batches:
        note = (
            f"{unknown_batches} 批（{unknown_quantity} 件）库龄待核对，"
            f"未计入滞销判定，需核对库存流水/期初来源"
        )
    return AgingAnalysis(
        status="ok",
        buckets=buckets,
        total_batches=total_batches,
        total_quantity=total_quantity,
        known_batches=known_batches,
        known_quantity=known_quantity,
        known_available=known_available,
        unknown_batches=unknown_batches,
        unknown_quantity=unknown_quantity,
        unknown_available=unknown_available,
        unknown_share_pct=_pct(unknown_quantity, total_quantity),
        unknown_reasons=tuple(reasons),
        slow_moving_quantity=slow_qty,
        slow_moving_available=slow_available,
        clearance_quantity=clearance_qty,
        truncated=truncated,
        note=note,
    )


# ------------------------------------------------------------------ 周转与资金
@dataclass(frozen=True)
class TurnoverMetrics:
    daily_sales: Decimal | None
    daily_sales_source: str
    days_of_supply: Decimal | None
    annual_turnover: Decimal | None
    inventory_value: Decimal | None
    slow_moving_value: Decimal | None
    clearance_value: Decimal | None
    note: str


def analyze_turnover(
    structure: InventoryStructure,
    aging: AgingAnalysis,
    *,
    daily_sales: Decimal | None,
    daily_sales_source: str,
    unit_cost: Decimal | None,
) -> TurnoverMetrics:
    sellable = structure.sellable
    notes: list[str] = []
    days_of_supply: Decimal | None = None
    annual_turnover: Decimal | None = None
    if sellable is None:
        notes.append("可售库存未知，无法计算可售天数与周转")
    elif daily_sales is None:
        notes.append("日均销量未知，无法计算可售天数与周转")
    elif daily_sales <= 0:
        notes.append("日均销量 ≤ 0（分母为 0），可售天数与周转返回未知，不输出无穷大")
    else:
        days_of_supply = (sellable / daily_sales).quantize(_TWO, rounding=ROUND_HALF_UP)
        if sellable > 0:
            annual_turnover = (daily_sales * Decimal(365) / sellable).quantize(_TWO, rounding=ROUND_HALF_UP)
        elif sellable == 0:
            notes.append("可售库存为 0，年化周转返回未知")

    inventory_value = (
        quantize_cent(sellable * unit_cost) if sellable is not None and unit_cost is not None else None
    )
    slow_value = (
        quantize_cent(aging.slow_moving_quantity * unit_cost)
        if unit_cost is not None and aging.status == "ok"
        else None
    )
    clearance_value = (
        quantize_cent(aging.clearance_quantity * unit_cost)
        if unit_cost is not None and aging.status == "ok"
        else None
    )
    return TurnoverMetrics(
        daily_sales=daily_sales,
        daily_sales_source=daily_sales_source,
        days_of_supply=days_of_supply,
        annual_turnover=annual_turnover,
        inventory_value=inventory_value,
        slow_moving_value=slow_value,
        clearance_value=clearance_value,
        note="；".join(notes),
    )


# ------------------------------------------------------------------ 建议
@dataclass(frozen=True)
class InventorySuggestion:
    action: str  # replenish | clearance | transfer | verify_aging
    priority: str  # high | medium | low
    title: str
    reason: str
    evidence: str
    requires_human_confirmation: bool = True
    executable: bool = False


def build_suggestions(
    structure: InventoryStructure,
    aging: AgingAnalysis,
    turnover: TurnoverMetrics,
    *,
    lead_days: int | None,
    safety_days: int | None,
) -> tuple[InventorySuggestion, ...]:
    out: list[InventorySuggestion] = []

    if aging.status == "missing":
        out.append(
            InventorySuggestion(
                action="verify_aging",
                priority="high",
                title="补齐库存账龄取证",
                reason=f"库存账龄不可用（{aging.note or '数据缺失'}）：不判定滞销/新品，不把未知按 0 天处理",
                evidence="取证：读取 /inventory-aging（sku 过滤）并核对 batch_no、age_days、bucket、reason",
            )
        )
    elif aging.unknown_batches:
        out.append(
            InventorySuggestion(
                action="verify_aging",
                priority="medium",
                title="核对「待核对」批次库龄",
                reason=(
                    f"{aging.unknown_batches} 批、{aging.unknown_quantity} 件库龄未知"
                    f"（占总数量 {aging.unknown_share_pct}%），未计入滞销结论"
                ),
                evidence="原因：" + "；".join(aging.unknown_reasons[:5])
                + (" 等" if len(aging.unknown_reasons) > 5 else ""),
            )
        )

    if turnover.days_of_supply is not None and lead_days is not None:
        cover = int(lead_days) + int(safety_days or 0)
        if cover > 0 and turnover.days_of_supply < Decimal(cover):
            priority = "high" if turnover.days_of_supply < Decimal(int(lead_days)) else "medium"
            out.append(
                InventorySuggestion(
                    action="replenish",
                    priority=priority,
                    title="补货评估（在自动补货中核算）",
                    reason=(
                        f"可售天数 {turnover.days_of_supply} 天低于交期 {lead_days} 天 + 安全天数 "
                        f"{int(safety_days or 0)} 天 = {cover} 天，断货风险上升；本模块不给出采购量、不下单"
                    ),
                    evidence=(
                        f"可售 {structure.sellable} 件 ÷ 日均销量 {turnover.daily_sales} 件/天"
                        f"（来源：{turnover.daily_sales_source}）"
                    ),
                )
            )

    clearance_reasons: list[str] = []
    clearance_evidence: list[str] = []
    if aging.status == "ok" and aging.clearance_quantity > 0:
        value_text = (
            f"占用资金 ¥{turnover.clearance_value}"
            if turnover.clearance_value is not None
            else "占用资金未知（缺单位成本）"
        )
        clearance_reasons.append(
            f"已核实账龄 >180 天（181–365 / >365）库存 {aging.clearance_quantity} 件，{value_text}"
        )
        clearance_evidence.append(
            "账龄分桶：" + "、".join(
                f"{b.bucket}={b.quantity} 件" for b in aging.buckets if b.bucket in CLEARANCE_BUCKETS
            )
        )
    if turnover.days_of_supply is not None and turnover.days_of_supply > CLEARANCE_DAYS_OF_SUPPLY:
        clearance_reasons.append(
            f"可售天数 {turnover.days_of_supply} 天 > {CLEARANCE_DAYS_OF_SUPPLY} 天"
        )
        clearance_evidence.append(
            f"可售 {structure.sellable} 件 ÷ 日均销量 {turnover.daily_sales} 件/天"
        )
    if clearance_reasons:
        out.append(
            InventorySuggestion(
                action="clearance",
                priority="medium",
                title="清库/促销评估",
                reason="；".join(clearance_reasons) + "。仅建议评估，不自动改价、不创建清仓/移除单",
                evidence="；".join(clearance_evidence),
            )
        )

    if (
        structure.fba_sellable == 0
        and structure.local_sellable is not None
        and structure.local_sellable > 0
        and turnover.daily_sales is not None
        and turnover.daily_sales > 0
    ):
        out.append(
            InventorySuggestion(
                action="transfer",
                priority="medium",
                title="调拨/补发 FBA 评估",
                reason=(
                    f"FBA 可售为 0、本地可售 {structure.local_sellable} 件，日均销量 {turnover.daily_sales} 件/天；"
                    "若持续有销量，评估补发 FBA；仅建议，不自动创建调拨或货件"
                ),
                evidence=f"本地可售 {structure.local_sellable} 件 / FBA 可售 0 件，可售天数 {turnover.days_of_supply} 天",
            )
        )
    return tuple(out)


# ------------------------------------------------------------------ 汇总
@dataclass(frozen=True)
class InventoryOptimizationResult:
    sku: str
    as_of: date | None
    source: str
    structure: InventoryStructure
    aging: AgingAnalysis
    turnover: TurnoverMetrics
    suggestions: tuple[InventorySuggestion, ...]
    data_gaps: tuple[str, ...]
    evidence_requests: tuple[str, ...]
    assumptions: tuple[str, ...]
    limitations: tuple[str, ...]
    explanation: str

    def as_metrics(self) -> dict[str, Any]:
        def s(value: Any) -> str | None:
            return str(value) if value is not None else None

        return {
            "sellable": s(self.structure.sellable),
            "local_sellable": s(self.structure.local_sellable),
            "fba_sellable": s(self.structure.fba_sellable),
            "reserved": s(self.structure.reserved),
            "unavailable": s(self.structure.unavailable),
            "daily_sales": s(self.turnover.daily_sales),
            "daily_sales_source": self.turnover.daily_sales_source,
            "days_of_supply": s(self.turnover.days_of_supply),
            "annual_turnover": s(self.turnover.annual_turnover),
            "inventory_value": s(self.turnover.inventory_value),
            "slow_moving_quantity": s(self.aging.slow_moving_quantity),
            "slow_moving_value": s(self.turnover.slow_moving_value),
            "aging_status": self.aging.status,
            "unknown_batches": self.aging.unknown_batches,
            "unknown_quantity": s(self.aging.unknown_quantity),
        }


def _coerce_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def explain_inventory(result: InventoryOptimizationResult) -> str:
    """确定性拼装解释：只复述数字与规则触发情况，不改变结论。"""
    s = result.structure
    t = result.turnover
    a = result.aging
    parts = [
        f"[{result.sku}] 可售库存 {s.sellable if s.sellable is not None else '未知'} 件"
        f"（本地 {s.local_sellable if s.local_sellable is not None else '未知'} / "
        f"FBA {s.fba_sellable if s.fba_sellable is not None else '未知'}），"
        f"预留 {s.reserved if s.reserved is not None else '未知'}、"
        f"不可用 {s.unavailable if s.unavailable is not None else '未知'}。",
    ]
    if t.days_of_supply is not None:
        parts.append(
            f"按日均销量 {t.daily_sales} 件/天（来源：{t.daily_sales_source}）计算，"
            f"可售天数 {t.days_of_supply} 天、年化周转 {t.annual_turnover if t.annual_turnover is not None else '未知'} 次。"
        )
    else:
        parts.append(f"可售天数/周转未知：{t.note or '缺销量或库存数据'}。")
    if a.status == "ok":
        parts.append(
            f"账龄已核实 {a.known_batches} 批/{a.known_quantity} 件，其中 91 天以上滞销 {a.slow_moving_quantity} 件；"
            f"待核对 {a.unknown_batches} 批/{a.unknown_quantity} 件（单独列示，不计入滞销）。"
        )
    else:
        parts.append(f"账龄：{a.note or '未知'}，不判定滞销/新品。")
    if result.suggestions:
        parts.append("触发的建议：" + "；".join(f"{x.title}[{x.priority}]" for x in result.suggestions) + "。")
    else:
        parts.append("未触发补货/清库/调拨/账龄取证建议。")
    parts.append("以上仅分析与建议，全部需人工确认，不执行任何库存修改动作。")
    return " ".join(parts)


def analyze_inventory(
    *,
    sku: str,
    as_of: date | str | None,
    source: str,
    inventory_rows: Sequence[Mapping[str, Any]],
    aging_rows: Sequence[Mapping[str, Any]],
    aging_available: bool = True,
    aging_truncated: bool = False,
    daily_sales: Any = None,
    daily_sales_source: str = "unknown",
    unit_cost: Any = None,
    lead_days: int | None = None,
    safety_days: int | None = None,
) -> InventoryOptimizationResult:
    """纯确定性库存优化分析：输入行数据与参数，输出结构、账龄、周转、建议与数据缺口。"""
    structure = analyze_structure(inventory_rows)
    aging = analyze_aging(
        aging_rows,
        available=aging_available,
        truncated=aging_truncated,
        inventory_sellable=structure.sellable,
    )
    daily = _dec_or_none(daily_sales)
    cost = _dec_or_none(unit_cost)
    turnover = analyze_turnover(
        structure, aging, daily_sales=daily, daily_sales_source=daily_sales_source, unit_cost=cost
    )
    suggestions = build_suggestions(
        structure, aging, turnover, lead_days=lead_days, safety_days=safety_days
    )

    gaps: list[str] = list(structure.data_gaps)
    requests: list[str] = []
    if not inventory_rows:
        gaps.append("库存记录为空（未读取到 /inventory 或金样库存行）")
        requests.append("读取 /inventory（sku 过滤）并核对 warehouse_name、quantity、available")
    if aging.status == "missing":
        gaps.append(f"账龄缺失：{aging.note}")
        requests.append("读取 /inventory-aging（sku 过滤）核对 batch_no、age_days、bucket、reason")
    elif aging.unknown_batches:
        gaps.append(
            f"{aging.unknown_batches} 批库龄待核对（{aging.unknown_quantity} 件），不计入滞销"
        )
        requests.append("核对「待核对」批次的库存流水 / 期初来源（/stock/balances 或库存流水）")
    if aging.truncated:
        gaps.append("账龄仅取分页上限批次（其余批次未纳入本次汇总），需缩小查询范围或补取剩余页面")
    if cost is None:
        gaps.append("缺单位成本（/products.cost），库存资金占用与滞销金额未知")
    if daily is None:
        gaps.append("缺销量窗口，可售天数与周转未知（可先运行销量预测/补货读取销量）")
    elif daily <= 0:
        gaps.append("日均销量为 0，可售天数与周转按未知处理（零分母不输出 ∞）")
    if lead_days is None:
        gaps.append("缺交期（/products.procurement_lead_days），无法判断覆盖缺口")
    if structure.sellable is None:
        gaps.append("可售库存未知（库存行缺少 quantity/available）")
    if structure.unavailable is None and inventory_rows:
        requests.append("读取 /stock/balances（按仓库筛选）核对次品/其他不可用库存")
    if turnover.inventory_value is None and structure.sellable is not None:
        gaps.append("库存资金占用金额未知（缺单位成本）")

    assumptions = (
        "可售库存优先取 available，缺失时回退 quantity；预留 = quantity − available；不可用 = defective + unavailable_other",
        "仓库名包含 FBA/亚马逊/Amazon 视为 FBA 仓，其余视为本地仓",
        "账龄分桶用 /inventory-aging 的 bucket；age_days 为空或 bucket=待核对 一律单列「未知」，不计入滞销/新品",
        "滞销 = 已核实账龄 91 天及以上批次；清库关注 = 已核实 >180 天或可售天数 >180 天",
        "可售天数 = 可售库存 ÷ 日均销量；年化周转 = 日均销量 × 365 ÷ 可售库存；分母 ≤0 返回未知",
        "日均销量优先用销量预测基线（确定性 7d/30d 均线），预测未知时回退最长窗口日均或未知",
    )
    limitations = (
        "只输出分析与建议，不修改库存、不自动改价、不创建调拨/清仓/采购单",
        "建议全部需人工确认；补货量以自动补货 Agent 的确定性公式为准",
        "账龄未知批次不能判为滞销或新品；缺成本/销量的金额与天数显示为未知，不按 0 处理",
        "促销与断货原因无法由窗口聚合证明，需人工核实",
    )
    result = InventoryOptimizationResult(
        sku=sku,
        as_of=_coerce_date(as_of),
        source=source,
        structure=structure,
        aging=aging,
        turnover=turnover,
        suggestions=suggestions,
        data_gaps=tuple(gaps),
        evidence_requests=tuple(requests),
        assumptions=assumptions,
        limitations=limitations,
        explanation="",
    )
    return InventoryOptimizationResult(**{**result.__dict__, "explanation": explain_inventory(result)})


__all__ = [
    "AGING_BUCKETS",
    "AgingAnalysis",
    "AgingBucketSummary",
    "InventoryOptimizationResult",
    "InventoryStructure",
    "InventorySuggestion",
    "SLOW_BUCKETS",
    "TurnoverMetrics",
    "UNKNOWN_BUCKET",
    "WarehouseStock",
    "analyze_aging",
    "analyze_inventory",
    "analyze_structure",
    "analyze_turnover",
    "bucket_from_age",
    "build_suggestions",
    "explain_inventory",
    "is_fba_scope",
    "normalize_bucket",
]
