"""智能供应链 Agent · 自动补货输入构造：演示金样 / 真实 ERP / 离线金样 JSON。

指标口径统一对齐 `docs/02_replenishment_decision_parameters.md`：
- 决策计算链：daily_avg、target_arrival_date、target_qty、effective_in_transit、
  net_gap、suggested_qty、cargo_value、status、approval_route；
- 库存事实：on_hand（本地可售）、fba（FBA 可售）、reserved（账面−可售）、
  unavailable（defective + unavailable_other）；净缺口只扣可售 on_hand + fba + 有效在途。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Mapping, Sequence

from src.domain.money import to_decimal

_ACTIVE_SUPPLIER_KEYWORDS = ("启用", "合作中", "正常")  # ERP 供应商主数据中表示在用/可合作的状态
from src.rules.activities import (
    ActivityWindow,
    combine_activity_calendars,
    load_activity_calendar,
    load_erp_promotion_calendar,
    window_for,
)
from src.rules.inventory_optimization import is_fba_scope
from src.rules.replenishment import InTransitShipment, SalesWindow
from src.rules.suppliers import SupplierOffer

DEMO_SKU = "TEE-RD-S"
DEMO_AS_OF = date(2026, 3, 31)
DEMO_BUDGET = Decimal("10000")


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _nullable_decimal(value: Any) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return to_decimal(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class InventoryFacts:
    """库存事实：两组指标中与「手里有什么」相关的一列。"""

    on_hand: Decimal | None
    fba: Decimal | None
    reserved: Decimal | None
    unavailable: Decimal | None
    records: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_records(cls, records: Sequence[Mapping[str, Any]]) -> "InventoryFacts":
        """按 scope 聚合：available 缺省回退 quantity；缺失则 None，不臆造 0。"""
        usable: dict[str, Decimal] = {}
        reserved_total = Decimal("0")
        reserved_known = True
        unavailable_total = Decimal("0")
        rows = [dict(r) for r in records]
        for row in rows:
            qty = _nullable_decimal(row.get("quantity"))
            available = _nullable_decimal(row.get("available"))
            sellable = available if available is not None else qty
            if sellable is None:
                continue
            scope = "fba" if is_fba_scope(row.get("warehouse_name")) else "local"
            usable[scope] = usable.get(scope, Decimal("0")) + sellable
            if qty is None or available is None:
                reserved_known = False
            else:
                reserved_total += qty - available
            defective = _nullable_decimal(row.get("defective")) or Decimal("0")
            other = _nullable_decimal(row.get("unavailable_other")) or Decimal("0")
            unavailable_total += defective + other
        return cls(
            on_hand=usable.get("local"),
            fba=usable.get("fba"),
            reserved=reserved_total if reserved_known else None,
            unavailable=unavailable_total,
            records=tuple(rows),
        )

    def as_metrics(self) -> dict[str, Any]:
        return {
            "on_hand": str(self.on_hand) if self.on_hand is not None else None,
            "fba": str(self.fba) if self.fba is not None else None,
            "reserved": str(self.reserved) if self.reserved is not None else None,
            "unavailable": str(self.unavailable) if self.unavailable is not None else None,
        }


@dataclass(frozen=True)
class ReplenishmentInputs:
    sku: str
    as_of: date
    sales_windows: tuple[SalesWindow, ...]
    inventory: InventoryFacts
    shipments: tuple[InTransitShipment, ...]
    lead_days: int | None
    safety_days: int | None
    moq: int | None
    carton_qty: int | None
    unit_cost: Decimal | None
    budget_limit: Decimal | None
    offers: tuple[SupplierOffer, ...] = ()
    source: str = "erp"  # "demo" | "erp" | "golden"
    evidence: dict[str, Any] = field(default_factory=dict)
    use_forecast: bool = False  # True 时目标库存改用销量预测基线日均
    daily_units: tuple[tuple[str, int], ...] = ()  # 逐日净销量序列（仅用于疑似异常标注）
    activity_windows: tuple[ActivityWindow, ...] = ()  # 已登记活动窗口（剔除活动峰值，FR-019）
    supplier_master_codes: tuple[str, ...] = ()  # 供应商主数据编码（写回权威校验，FR-028）


# ------------------------------------------------------------------ 演示金样
# 来源：docs/02_replenishment_decision_parameters.md §三（TEE-RD-S @ 2026-03-31）
_DEMO_OFFERS = (
    SupplierOffer("SUP-A", "演示供应商A", "ok", "14.20", 10, 100),
    SupplierOffer("SUP-B", "演示供应商B", "ok", "15.60", 5, 50, quality_note="质量下降"),
    SupplierOffer("SUP-C", "演示供应商C", "pending", "12.00", 20, 100),
)


def build_demo_inputs(
    *,
    sku: str = DEMO_SKU,
    as_of: date | str = DEMO_AS_OF,
    budget_limit: Any = DEMO_BUDGET,
    offers: Sequence[SupplierOffer] | None = None,
    use_forecast: bool = False,
) -> ReplenishmentInputs:
    """严格复现参数说明 §三的勾稽示例：4 × (20+14)=136，净缺口 51，建议 72，货值 2808。"""
    day = _coerce_date(as_of)
    if sku != DEMO_SKU or day != DEMO_AS_OF:
        raise ValueError(
            f"演示金样仅覆盖 {DEMO_SKU} @ {DEMO_AS_OF:%Y-%m-%d}；其他 SKU/日期请切换真实 ERP 或离线金样"
        )
    facts = InventoryFacts(
        on_hand=Decimal("15"),
        fba=Decimal("70"),
        reserved=Decimal("90"),
        unavailable=Decimal("114"),
    )
    resolved_offers = tuple(offers) if offers is not None else _DEMO_OFFERS
    return ReplenishmentInputs(
        sku=sku,
        as_of=day,
        sales_windows=(SalesWindow(7, 28), SalesWindow(30, 120)),
        inventory=facts,
        shipments=(),
        lead_days=20,
        safety_days=14,
        moq=24,
        carton_qty=24,
        unit_cost=Decimal("39"),
        budget_limit=to_decimal(budget_limit),
        offers=resolved_offers,
        source="demo",
        use_forecast=use_forecast,
        supplier_master_codes=tuple(o.supplier_code for o in resolved_offers),
        evidence={
            "source_doc": "docs/02_replenishment_decision_parameters.md §三",
            "daily_avg_basis": "30 天净销量 120 ÷ 30 = 4 件/天",
            "inventory_facts_basis": "现存 15、FBA 可售 70、预留 90、不可用 114",
            "offers_basis": "演示报价（SUP-C 不合规剔除；合规过滤后 SUP-B 推荐）",
            "activity_calendar": "演示金样为固定口径（§三），不做活动峰值剔除",
            "activity_excluded_orders": 0,
            "activity_excluded_units": 0,
            "supplier_master_source": "demo_offers",
            "supplier_master_codes": [o.supplier_code for o in resolved_offers],
        },
    )


# ------------------------------------------------------------------ 离线金样 JSON
def build_golden_inputs(
    store: Any,
    *,
    sku: str,
    as_of: date | str,
    budget_limit: Any = DEMO_BUDGET,
    safety_days: int | None = None,
    use_forecast: bool = False,
    activities_file: Any = None,
) -> ReplenishmentInputs:
    """从 data/golden/*.json 只读加载；用于离线开发与回归。"""
    day = _coerce_date(as_of)
    products = [p for p in store.load("products") if p.get("sku") == sku]
    product = products[0] if products else {}
    inventory = [r for r in store.load("inventory") if r.get("sku") == sku]
    shipments = [s for s in store.load("shipments") if s.get("sku") == sku]
    quotes = [q for q in store.load("supplier_quotes") if q.get("sku") == sku]
    suppliers = {s.get("supplier_code"): s for s in store.load("suppliers")}
    replenish = [r for r in store.load("replenishment") if r.get("sku") == sku]
    raw_orders = store.load("sales_orders")
    calendar = load_activity_calendar(activities_file, sku=sku)
    excluded: dict[str, Any] = {"order_sns": set(), "units": 0}
    orders = _sales_windows_from_orders(
        raw_orders, sku, day, (7, 30), activity_windows=calendar.windows, excluded=excluded
    )
    daily_units = _daily_units_from_orders(
        raw_orders, sku, day, 30, activity_windows=calendar.windows, excluded=excluded
    )
    supplier_codes = tuple(str(code) for code in suppliers if code)

    offers = tuple(
        SupplierOffer(
            supplier_code=q["supplier_code"],
            supplier_name=str(suppliers.get(q["supplier_code"], {}).get("name") or q.get("supplier_name") or q["supplier_code"]),
            compliance=str(suppliers.get(q["supplier_code"], {}).get("compliance", "ok")),
            price=q.get("unit_price", "0"),
            lead_days=int(q.get("lead_days") or 0),
            moq=int(q.get("moq") or q.get("minimum_quantity") or 0),
            quality_note=q.get("quality_note"),
        )
        for q in quotes
        if q.get("enabled", True)
    )
    return ReplenishmentInputs(
        sku=sku,
        as_of=day,
        sales_windows=orders,
        inventory=InventoryFacts.from_records(inventory),
        shipments=tuple(
            InTransitShipment(
                shipment_no=str(s.get("shipment_id") or s.get("shipment_name") or ""),
                quantity=int(s.get("quantity") or 0),
                status=str(s.get("status") or "confirmed"),
                expected_available_date=s.get("expected_arrival_date") or s.get("expected_available_date"),
            )
            for s in shipments
        ),
        lead_days=_as_int(product.get("procurement_lead_days")),
        safety_days=safety_days if safety_days is not None else _as_int((replenish[0] if replenish else {}).get("safety_days")),
        moq=_as_int(product.get("moq")),
        carton_qty=_as_int(product.get("default_carton_qty")),
        unit_cost=_nullable_decimal(product.get("cost")),
        budget_limit=to_decimal(budget_limit),
        offers=offers,
        source="golden",
        use_forecast=use_forecast,
        daily_units=daily_units,
        activity_windows=calendar.windows,
        supplier_master_codes=supplier_codes,
        evidence={
            "source": f"data/golden/ ({sku})",
            "sales_windows": f"{len(orders)} 个",
            "daily_units_days": len(daily_units),
            "activity_calendar_status": calendar.status,
            "activity_calendar_note": calendar.note,
            "activity_windows": [w.text for w in calendar.windows],
            "activity_excluded_orders": len(excluded["order_sns"]),
            "activity_excluded_units": excluded["units"],
            "supplier_master_source": "golden_suppliers",
            "supplier_master_codes": list(supplier_codes),
        },
    )


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_cancelled(order: Mapping[str, Any]) -> bool:
    for key in ("status", "status_text", "fulfillment_status", "payment_status"):
        text = str(order.get(key) or "").lower()
        if "取消" in text or "cancel" in text:
            return True
    return False


def _order_sku_units(order: Mapping[str, Any], sku: str) -> int:
    items = order.get("item_list") or []
    if not isinstance(items, list):
        return 0
    units = 0
    for item in items:
        if isinstance(item, dict) and item.get("sku") == sku:
            qty = _as_int(item.get("quantity"))
            if qty is not None and qty > 0:
                units += qty
    return units


def _exclude_for_activity(
    order: Mapping[str, Any], order_day: date, sku: str,
    activity_windows: Sequence[ActivityWindow], excluded: dict[str, Any] | None,
) -> bool:
    """活动窗口内的订单计入剔除统计（按订单号去重，不重复计）；无窗口不剔除。"""
    if not activity_windows or window_for(order_day, sku, activity_windows) is None:
        return False
    if excluded is not None:
        order_key = str(order.get("order_sn") or order.get("id") or f"{order_day.isoformat()}-{id(order)}")
        seen = excluded.setdefault("order_sns", set())
        if order_key not in seen:
            seen.add(order_key)
            excluded["units"] = int(excluded.get("units") or 0) + _order_sku_units(order, sku)
    return True


def _sales_windows_from_orders(
    orders: Sequence[Mapping[str, Any]],
    sku: str,
    as_of: date,
    windows: Sequence[int],
    *,
    activity_windows: Sequence[ActivityWindow] = (),
    excluded: dict[str, Any] | None = None,
) -> tuple[SalesWindow, ...]:
    """按 SKU + 订单时间窗口统计净销量，剔除取消订单与活动窗口内订单（FR-019）；数据缺失返回 None。"""
    result: list[SalesWindow] = []
    for days in windows:
        start = as_of - timedelta(days=days - 1)
        total = 0
        found_any = False
        for order in orders:
            ts = order.get("order_time") or order.get("created_at")
            if not ts:
                continue
            try:
                order_day = _coerce_date(ts)
            except ValueError:
                continue
            if not (start <= order_day <= as_of):
                continue
            if _is_cancelled(order):
                continue
            if _exclude_for_activity(order, order_day, sku, activity_windows, excluded):
                continue
            items = order.get("item_list") or []
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or item.get("sku") != sku:
                    continue
                found_any = True
                qty = _as_int(item.get("quantity"))
                if qty is not None:
                    total += qty
        result.append(SalesWindow(days, total if found_any else None))
    return tuple(result)


def _daily_units_from_orders(
    orders: Sequence[Mapping[str, Any]],
    sku: str,
    as_of: date,
    days: int,
    *,
    activity_windows: Sequence[ActivityWindow] = (),
    excluded: dict[str, Any] | None = None,
) -> tuple[tuple[str, int], ...]:
    """按 SKU 汇总逐日净销量（含 0 销量日，剔除取消与活动窗口内订单）；无订单日为 0，不是缺失。"""
    if days <= 0:
        return ()
    start = as_of - timedelta(days=days - 1)
    totals: dict[date, int] = {start + timedelta(days=i): 0 for i in range(days)}
    for order in orders:
        ts = order.get("order_time") or order.get("created_at")
        if not ts:
            continue
        try:
            order_day = _coerce_date(ts)
        except ValueError:
            continue
        if order_day not in totals or _is_cancelled(order):
            continue
        if _exclude_for_activity(order, order_day, sku, activity_windows, excluded):
            continue
        items = order.get("item_list") or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("sku") != sku:
                continue
            qty = _as_int(item.get("quantity"))
            if qty is not None and qty > 0:
                totals[order_day] += qty
    return tuple((day.isoformat(), totals[day]) for day in sorted(totals))


# ------------------------------------------------------------------ 真实 ERP
def _latest_enabled_quotes(
    erp: Any, sku: str, as_of: date, max_pages: int | None = 20
) -> list[dict[str, Any]]:
    """取 SKU 报价：enabled + 最新 version + 有效期覆盖 as_of；同 supplier_code 去重。"""
    rows = list(erp.iter_items("supplier_quotes", {"sku": sku}, max_pages=max_pages))
    best: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not row.get("enabled", True):
            continue
        # 有效期以 as_of 与 valid_from/valid_to 判定；ERP 的 status=expired 按拉取当日计算，
        # 回看历史观察日时若窗口仍覆盖 as_of 应视为有效；明确禁用/作废状态仍剔除。
        if str(row.get("status") or "").lower() in {"disabled", "void", "invalid"}:
            continue
        valid_from = _nullable_date(row.get("valid_from"))
        valid_to = _nullable_date(row.get("valid_to"))
        if valid_from and as_of < valid_from:
            continue
        if valid_to and as_of > valid_to:
            continue
        code = str(row.get("supplier_code") or "")
        if not code:
            continue
        version = _as_int(row.get("version")) or 0
        prev = best.get(code)
        if prev is None or version > (_as_int(prev.get("version")) or 0):
            best[code] = dict(row)
    return list(best.values())


def _nullable_date(value: Any) -> date | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return _coerce_date(value)
    except ValueError:
        return None


def build_erp_inputs(
    erp: Any,
    *,
    sku: str,
    as_of: date | str = DEMO_AS_OF,
    budget_limit: Any = DEMO_BUDGET,
    sales_days: int = 30,
    safety_days_override: int | None = None,
    sales_max_pages: int = 100,
    quotes_max_pages: int = 20,
    include_shipments: bool = False,
    use_forecast: bool = False,
    activities_file: Any = None,
) -> ReplenishmentInputs:
    """从真实 ERP 按条件下推读取：products / replenishment / inventory / sales-orders / supplier-quotes / suppliers / shipments。

    `/sales-orders` 约 115 万单，强制按 date_from/date_to 下推过滤，禁止全表拉取；
    `/shipments` 无 SKU 过滤参数且缺 ETA 明细时保守不抵扣，避免臆造。
    """
    day = _coerce_date(as_of)
    product_rows = list(erp.iter_items("products", {"sku": sku}, max_pages=5))
    product = product_rows[0] if product_rows else {}
    replenish_rows = list(erp.iter_items("replenishment", {"sku": sku}, max_pages=10))
    replenishment = min(
        replenish_rows, key=lambda r: abs((_nullable_date(r.get("created_at")) or day) - day).days
    ) if replenish_rows else {}

    start = day - timedelta(days=sales_days - 1)
    orders = list(
        erp.iter_items(
            "sales_orders",
            {"date_from": start.isoformat(), "date_to": day.isoformat()},
            max_pages=sales_max_pages,
        )
    )
    local_calendar = load_activity_calendar(activities_file, sku=sku)
    erp_calendar = load_erp_promotion_calendar(erp, sku=sku)
    calendar = combine_activity_calendars(local_calendar, erp_calendar)
    excluded: dict[str, Any] = {"order_sns": set(), "units": 0}
    windows = _sales_windows_from_orders(
        orders, sku, day, (7, sales_days), activity_windows=calendar.windows, excluded=excluded
    )
    daily_units = _daily_units_from_orders(
        orders, sku, day, sales_days, activity_windows=calendar.windows, excluded=excluded
    )

    inventory_rows = list(erp.iter_items("inventory", {"sku": sku}, max_pages=20))
    facts = InventoryFacts.from_records(inventory_rows)

    # 货件接口无 SKU 过滤参数且无 SKU 粒度数量；默认保守不抵扣，必要时显式开启扫描
    shipment_rows = list(erp.iter_items("shipments", max_pages=5)) if include_shipments else []
    matched_shipments: list[InTransitShipment] = []
    for row in shipment_rows:
        name = str(row.get("shipment_name") or "")
        if sku not in name:
            continue
        eta = _nullable_date(row.get("expected_arrival_date"))
        qty = _as_int(row.get("quantity"))
        if eta is None or qty is None or qty <= 0:
            continue
        status_text = str(row.get("status_text") or "")
        confirmed = "待配货" not in status_text and "取消" not in status_text
        matched_shipments.append(
            InTransitShipment(
                shipment_no=str(row.get("shipment_id") or ""),
                quantity=qty,
                status="confirmed" if confirmed else "pending",
                expected_available_date=eta,
            )
        )

    quotes = _latest_enabled_quotes(erp, sku, day, max_pages=quotes_max_pages)
    supplier_rows = list(erp.iter_items("suppliers", max_pages=20))
    suppliers = {str(r.get("supplier_code")): r for r in supplier_rows}
    supplier_codes = tuple(str(r.get("supplier_code")) for r in supplier_rows if r.get("supplier_code"))
    offers: list[SupplierOffer] = []
    for q in quotes:
        code = str(q.get("supplier_code") or "")
        sup = suppliers.get(code, {})
        supplier_status = str(sup.get("status_text") or "")
        compliant = any(k in supplier_status for k in _ACTIVE_SUPPLIER_KEYWORDS) and bool(q.get("enabled"))
        offers.append(
            SupplierOffer(
                supplier_code=code,
                supplier_name=str(sup.get("name") or q.get("supplier_name") or code),
                compliance="ok" if compliant else "pending",
                price=q.get("unit_price", "0"),
                lead_days=int(q.get("lead_days") or 0),
                moq=int(q.get("minimum_quantity") or q.get("moq") or 0),
                quality_note=q.get("quality_note"),
            )
        )

    safety = safety_days_override if safety_days_override is not None else _as_int(replenishment.get("safety_days"))
    return ReplenishmentInputs(
        sku=sku,
        as_of=day,
        sales_windows=windows,
        inventory=facts,
        shipments=tuple(matched_shipments),
        lead_days=_as_int(product.get("procurement_lead_days")),
        safety_days=safety,
        moq=_as_int(product.get("moq")),
        carton_qty=_as_int(product.get("default_carton_qty")),
        unit_cost=_nullable_decimal(product.get("cost")),
        budget_limit=to_decimal(budget_limit),
        offers=tuple(offers),
        source="erp",
        use_forecast=use_forecast,
        daily_units=daily_units,
        activity_windows=calendar.windows,
        supplier_master_codes=supplier_codes,
        evidence={
            "source": "真实 ERP（只读 GET）",
            "products_rows": len(product_rows),
            "replenishment_rows": len(replenish_rows),
            "sales_orders_scanned": len(orders),
            "sales_date_range": f"{start.isoformat()} ~ {day.isoformat()}",
            "inventory_rows": len(inventory_rows),
            "supplier_quotes": len(offers),
            "shipments_scanned": len(shipment_rows),
            "shipments_matched_with_eta": len(matched_shipments),
            "shipments_policy": "已扫描并仅计入可确认 SKU/ETA/数量" if include_shipments else "保守不抵扣：/shipments 无 SKU 过滤参数且无 SKU 粒度数量字段",
            "safety_days_source": "参数覆盖" if safety_days_override is not None else "/replenishment.safety_days",
            "activity_calendar_status": calendar.status,
            "activity_calendar_note": calendar.note,
            "activity_calendar_path": calendar.path,
            "activity_calendar_local_status": local_calendar.status,
            "activity_calendar_erp_status": erp_calendar.status,
            "activity_calendar_erp_note": erp_calendar.note,
            "activity_windows": [w.text for w in calendar.windows],
            "erp_promotion_windows": [w.text for w in erp_calendar.windows],
            "activity_excluded_orders": len(excluded["order_sns"]),
            "activity_excluded_units": excluded["units"],
            "supplier_master_source": "erp_suppliers",
            "supplier_master_codes": list(supplier_codes),
        },
    )
