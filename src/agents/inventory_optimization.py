"""智能供应链 Agent · 库存优化输入构造与执行（只读 + 只建议，不执行任何库存动作）。

数据源：
- 真实 ERP（只读 GET）：/inventory、/inventory-aging（实测 limit 上限 100，按 offset 翻页，最多 20 页并记录截断）、
  /products（成本、交期）、/replenishment（安全天数）、/sales-orders（30d 销量窗口 → 销量预测基线）；
- 离线金样 JSON：data/golden/{inventory,inventory_aging,products,sales_orders,replenishment}.json。

口径：账龄缺失/待核对一律标注未知并给取证清单；缺成本/销量/交期 → 金额与天数未知，不按 0 处理。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from src.agents.replenishment_inputs import (
    _as_int,
    _coerce_date,
    _daily_units_from_orders,
    _nullable_decimal,
    _sales_windows_from_orders,
    build_erp_inputs,
)
from src.domain.errors import DomainError, ERPError
from src.rules.forecast import forecast_sales
from src.rules.inventory_optimization import InventoryOptimizationResult, analyze_inventory

AGING_QUERY_LIMIT = 100  # 实测服务端 limit 上限 100（200 返回 400 分页参数越界）
AGING_MAX_PAGES = 20


@dataclass(frozen=True)
class InventoryOptimizationInputs:
    sku: str
    as_of: date
    inventory_rows: tuple[dict[str, Any], ...] = ()
    aging_rows: tuple[dict[str, Any], ...] = ()
    aging_available: bool = True
    aging_truncated: bool = False
    daily_sales: Decimal | None = None
    daily_sales_source: str = "unknown"
    unit_cost: Decimal | None = None
    lead_days: int | None = None
    safety_days: int | None = None
    source: str = "erp"
    evidence: dict[str, Any] = field(default_factory=dict)


def run_inventory_optimization(inputs: InventoryOptimizationInputs) -> InventoryOptimizationResult:
    """执行库存优化分析（纯规则计算，无副作用）。"""
    return analyze_inventory(
        sku=inputs.sku,
        as_of=inputs.as_of,
        source=inputs.source,
        inventory_rows=inputs.inventory_rows,
        aging_rows=inputs.aging_rows,
        aging_available=inputs.aging_available,
        aging_truncated=inputs.aging_truncated,
        daily_sales=inputs.daily_sales,
        daily_sales_source=inputs.daily_sales_source,
        unit_cost=inputs.unit_cost,
        lead_days=inputs.lead_days,
        safety_days=inputs.safety_days,
    )


def build_golden_inventory_inputs(
    store: Any,
    *,
    sku: str,
    as_of: date | str,
    safety_days: int | None = None,
) -> InventoryOptimizationInputs:
    """从 data/golden/*.json 只读加载库存优化输入。"""
    day = _coerce_date(as_of)
    inventory_rows = tuple(dict(r) for r in store.load("inventory") if r.get("sku") == sku)
    aging_available = store.has("inventory_aging")
    aging_rows = (
        tuple(dict(r) for r in store.load("inventory_aging") if r.get("sku") == sku)
        if aging_available
        else ()
    )
    product = next((p for p in store.load("products") if p.get("sku") == sku), {})
    raw_orders = store.load("sales_orders")
    windows = _sales_windows_from_orders(raw_orders, sku, day, (7, 30))
    daily_units = _daily_units_from_orders(raw_orders, sku, day, 30)
    fc = forecast_sales(windows, daily_units=daily_units)
    replenish = [r for r in store.load("replenishment") if r.get("sku") == sku]
    safety = (
        safety_days
        if safety_days is not None
        else _as_int((replenish[0] if replenish else {}).get("safety_days"))
    )
    return InventoryOptimizationInputs(
        sku=sku,
        as_of=day,
        inventory_rows=inventory_rows,
        aging_rows=aging_rows,
        aging_available=aging_available,
        aging_truncated=False,
        daily_sales=fc.baseline_daily if fc.ok else None,
        daily_sales_source="forecast_baseline" if fc.ok else "unknown",
        unit_cost=_nullable_decimal(product.get("cost")),
        lead_days=_as_int(product.get("procurement_lead_days")),
        safety_days=safety,
        source="golden",
        evidence={
            "source": f"data/golden/ ({sku})",
            "inventory_rows": len(inventory_rows),
            "aging_rows": len(aging_rows),
            "aging_dataset_present": aging_available,
            "forecast_status": fc.status,
            "forecast_baseline": str(fc.baseline_daily) if fc.baseline_daily is not None else None,
            "forecast_confidence": fc.confidence,
        },
    )


def build_erp_inventory_inputs(
    erp: Any,
    *,
    sku: str,
    as_of: date | str,
    safety_days_override: int | None = None,
    include_shipments: bool = False,
) -> InventoryOptimizationInputs:
    """从真实 ERP 只读读取库存优化输入；账龄读取失败时降级为「账龄未知」而非整步崩溃。"""
    day = _coerce_date(as_of)
    base = build_erp_inputs(
        erp,
        sku=sku,
        as_of=day,
        safety_days_override=safety_days_override,
        include_shipments=include_shipments,
    )
    fc = forecast_sales(base.sales_windows, daily_units=base.daily_units)

    aging_rows: tuple[dict[str, Any], ...] = ()
    aging_available = True
    aging_truncated = False
    aging_total: int | None = None
    aging_pages = 0
    aging_error: str | None = None
    try:
        rows: list[dict[str, Any]] = []
        fetched = 0
        while True:
            params: dict[str, Any] = {"sku": sku, "limit": AGING_QUERY_LIMIT, "offset": fetched}
            raw = erp.query_raw("inventory_aging", params)
            aging_pages += 1
            items = raw.get("items") if isinstance(raw, dict) else None
            page_items = [dict(r) for r in items if isinstance(r, dict)] if isinstance(items, list) else []
            total = raw.get("total") if isinstance(raw, dict) else None
            if isinstance(total, int):
                aging_total = total
            rows.extend(page_items)
            fetched += len(page_items)
            if not page_items or len(page_items) < AGING_QUERY_LIMIT:
                break
            if aging_total is not None and fetched >= aging_total:
                break
            if aging_pages >= AGING_MAX_PAGES:
                aging_truncated = True
                break
        aging_rows = tuple(rows)
    except (ERPError, DomainError) as exc:
        aging_available = False
        aging_error = f"{type(exc).__name__}: {exc}"

    return InventoryOptimizationInputs(
        sku=sku,
        as_of=day,
        inventory_rows=tuple(dict(r) for r in base.inventory.records),
        aging_rows=aging_rows,
        aging_available=aging_available,
        aging_truncated=aging_truncated,
        daily_sales=fc.baseline_daily if fc.ok else None,
        daily_sales_source="forecast_baseline" if fc.ok else "unknown",
        unit_cost=base.unit_cost,
        lead_days=base.lead_days,
        safety_days=base.safety_days,
        source="erp",
        evidence={
            "source": "真实 ERP（只读 GET）",
            "inventory_rows": len(base.inventory.records),
            "aging_rows": len(aging_rows),
            "aging_total": aging_total,
            "aging_query": f"inventory_aging {{sku, limit: {AGING_QUERY_LIMIT}, offset}}",
            "aging_pages": aging_pages,
            "aging_truncated": aging_truncated,
            "aging_error": aging_error,
            "forecast_status": fc.status,
            "forecast_baseline": str(fc.baseline_daily) if fc.baseline_daily is not None else None,
            "forecast_confidence": fc.confidence,
            "base_evidence": dict(base.evidence),
        },
    )


__all__ = [
    "InventoryOptimizationInputs",
    "build_erp_inventory_inputs",
    "build_golden_inventory_inputs",
    "run_inventory_optimization",
]
