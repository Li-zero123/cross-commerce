"""库存优化规则与输入构造测试（只读 + 只建议；账龄未知单列、零分母 None）。"""
from datetime import date
from decimal import Decimal

from src.agents.inventory_optimization import (
    build_erp_inventory_inputs,
    build_golden_inventory_inputs,
    run_inventory_optimization,
)
from src.config import GOLDEN_DIR
from src.domain.errors import ERPError
from src.repositories.memory import GoldenJsonStore
from src.rules.inventory_optimization import (
    UNKNOWN_BUCKET,
    analyze_aging,
    analyze_inventory,
    analyze_structure,
    analyze_turnover,
    normalize_bucket,
)


def test_structure_splits_scope_and_never_invents_zero():
    rows = [
        {"warehouse_name": "本地仓", "quantity": 100, "available": 80, "defective": 3, "unavailable_other": 2},
        {"warehouse_name": "美国FBA平台仓", "quantity": 50, "available": 40},
        {"warehouse_name": "海外仓-未填可售", "quantity": 12},
        {"warehouse_name": "缺失仓"},
    ]
    s = analyze_structure(rows)
    by_name = {r.warehouse_name: r for r in s.rows}
    assert by_name["本地仓"].scope == "local"
    assert by_name["美国FBA平台仓"].scope == "fba"
    assert by_name["海外仓-未填可售"].available == Decimal("12")  # available 缺失回退 quantity
    assert by_name["缺失仓"].available is None
    assert s.sellable == Decimal("132")  # 80 + 40 + 12，缺失行不计入
    assert s.local_sellable == Decimal("92") and s.fba_sellable == Decimal("40")
    assert s.reserved is None  # 存在缺 quantity/available 的行 → 预留未知，不按 0 处理
    assert s.unavailable == Decimal("5")
    assert any("缺失仓" in g for g in s.data_gaps)
    full = analyze_structure(rows[:2])
    assert full.reserved == Decimal("30")  # (100-80) + (50-40)
    assert analyze_structure([]).sellable is None
    # 数据源完全不含质量字段（真实 /inventory 现状）→ 不可用未知，不臆造 0
    no_quality = analyze_structure([{"warehouse_name": "本地仓", "quantity": 14, "available": 14}])
    assert no_quality.unavailable is None and no_quality.rows[0].unavailable is None
    assert any("不可用库存未知" in g for g in no_quality.data_gaps)


def test_aging_buckets_unknown_isolated_and_slow_moving_excludes_unknown():
    rows = [
        {"batch_no": "B1", "quantity": 180, "available": 175, "age_days": 12, "bucket": "0–30"},
        {"batch_no": "B2", "quantity": 70, "available": 60, "age_days": 120, "bucket": "91–180"},
        {"batch_no": "B3", "quantity": 20, "available": 15, "age_days": 240, "bucket": "181–365"},
        {"batch_no": "B4", "quantity": 30, "available": 30, "age_days": None, "bucket": UNKNOWN_BUCKET, "reason": "缺少库存流水"},
        {"batch_no": "B5", "quantity": 20, "available": 20, "age_days": None, "bucket": UNKNOWN_BUCKET},
        {"batch_no": "B6", "quantity": 10, "available": 10, "age_days": 45, "bucket": "31-60"},  # ASCII 连字符归一
    ]
    a = analyze_aging(rows)
    assert a.status == "ok"
    buckets = {b.bucket: b for b in a.buckets}
    assert buckets["31–60"].quantity == Decimal("10")  # 归一化到 en dash 分桶
    assert a.total_batches == 6 and a.total_quantity == Decimal("330")
    assert a.known_batches == 4 and a.known_quantity == Decimal("280")
    assert a.unknown_batches == 2 and a.unknown_quantity == Decimal("50")
    assert a.unknown_share_pct == Decimal("15.15")
    assert a.slow_moving_quantity == Decimal("90")  # 70 + 20；待核对 50 不计入
    assert a.clearance_quantity == Decimal("20")
    assert a.unknown_reasons[0] == "B4: 缺少库存流水"
    assert any("B5" in r for r in a.unknown_reasons)
    assert buckets["0–30"].share_pct is not None
    assert a.truncated is False


def test_aging_missing_empty_and_truncated():
    missing = analyze_aging([], available=False, truncated=True)
    assert missing.status == "missing" and "不可用" in missing.note and missing.truncated
    empty_with_sellable = analyze_aging([], inventory_sellable=Decimal("10"))
    assert empty_with_sellable.status == "missing"
    empty_no_stock = analyze_aging([], inventory_sellable=Decimal("0"))
    assert empty_no_stock.status == "empty"
    assert normalize_bucket("待核对", 10) == (UNKNOWN_BUCKET, True)  # 待核对优先视为未知
    assert normalize_bucket(None, 20) == ("0–30", False)
    assert normalize_bucket("未知bucket", 200) == ("181–365", False)


def test_turnover_zero_denominator_returns_none_and_missing_cost_unknown():
    structure = analyze_structure([{"warehouse_name": "本地仓", "quantity": 300, "available": 300}])
    aging = analyze_aging([])
    ok = analyze_turnover(
        structure, aging, daily_sales=Decimal("4"), daily_sales_source="forecast_baseline", unit_cost=Decimal("12.5")
    )
    assert ok.days_of_supply == Decimal("75.00")
    assert ok.annual_turnover == Decimal("4.87")  # 4*365/300
    assert ok.inventory_value == Decimal("3750.00")
    assert ok.slow_moving_value is None  # 账龄缺失不计算滞销金额

    zero = analyze_turnover(
        structure, aging, daily_sales=Decimal("0"), daily_sales_source="forecast_baseline", unit_cost=None
    )
    assert zero.days_of_supply is None and zero.annual_turnover is None
    assert "分母为 0" in zero.note
    assert zero.inventory_value is None

    unknown = analyze_turnover(structure, aging, daily_sales=None, daily_sales_source="unknown", unit_cost=None)
    assert unknown.days_of_supply is None and "日均销量未知" in unknown.note

    empty_stock = analyze_turnover(
        analyze_structure([]), aging, daily_sales=Decimal("1"), daily_sales_source="x", unit_cost=None
    )
    assert empty_stock.days_of_supply is None


def test_suggestions_cover_replenish_clearance_transfer_and_always_require_human():
    result = analyze_inventory(
        sku="SKU-1",
        as_of=date(2026, 12, 29),
        source="test",
        inventory_rows=[
            {"warehouse_name": "本地仓", "quantity": 100, "available": 90},
            {"warehouse_name": "美国FBA平台仓", "quantity": 10, "available": 0},
        ],
        aging_rows=[
            {"batch_no": "B1", "quantity": 20, "available": 20, "age_days": 200, "bucket": "181–365"},
            {"batch_no": "B2", "quantity": 30, "available": 30, "age_days": None, "bucket": "待核对", "reason": "缺少库存流水"},
        ],
        daily_sales=Decimal("0.5"),
        daily_sales_source="forecast_baseline",
        unit_cost=Decimal("12.50"),
        lead_days=20,
        safety_days=14,
    )
    actions = {s.action: s for s in result.suggestions}
    assert set(actions) == {"clearance", "transfer", "verify_aging"}
    # 可售 90 ÷ 0.5 = 180 天 ≥ 交期 20 + 安全 14 → 不触发补货
    assert result.turnover.days_of_supply == Decimal("180.00")
    assert actions["clearance"].priority == "medium"
    assert "20 件" in actions["clearance"].reason and "250.00" in actions["clearance"].reason
    assert "FBA 可售为 0" in actions["transfer"].reason
    assert actions["verify_aging"].priority == "medium" and "B2" in actions["verify_aging"].evidence
    for s in result.suggestions:
        assert s.requires_human_confirmation is True and s.executable is False
    assert any("缺单位成本" not in g for g in result.data_gaps)  # 成本已知时不报缺成本
    assert any("1 批库龄待核对" in g for g in result.data_gaps)
    assert "仅分析与建议" in result.explanation

    # 低覆盖：可售 10 件 ÷ 1 件/天 = 10 天 < 20+0 → 触发补货，且缺安全天数/成本时给数据缺口
    low = analyze_inventory(
        sku="SKU-2",
        as_of="2026-12-29",
        source="test",
        inventory_rows=[{"warehouse_name": "本地仓", "quantity": 10, "available": 10}],
        aging_rows=[],
        daily_sales=Decimal("1"),
        daily_sales_source="forecast_baseline",
        unit_cost=None,
        lead_days=20,
        safety_days=0,
    )
    assert any(s.action == "replenish" for s in low.suggestions)
    assert low.aging.status == "missing"
    assert any(s.action == "verify_aging" and s.priority == "high" for s in low.suggestions)
    assert any("缺单位成本" in g for g in low.data_gaps)
    assert low.turnover.inventory_value is None


def test_golden_inputs_and_result_end_to_end():
    store = GoldenJsonStore(GOLDEN_DIR)
    inp = build_golden_inventory_inputs(store, sku="DRS-RD-S", as_of=date(2026, 12, 29))
    res = run_inventory_optimization(inp)
    assert inp.source == "golden" and inp.aging_available is True
    assert res.structure.sellable == Decimal("300")
    assert res.aging.status == "ok"
    assert res.aging.known_quantity == Decimal("270") and res.aging.unknown_batches == 2
    assert res.aging.slow_moving_quantity == Decimal("90")
    assert res.turnover.days_of_supply is not None
    assert res.turnover.inventory_value == Decimal("3750.00")
    assert any(s.action == "verify_aging" for s in res.suggestions)
    assert res.evidence_requests


class _FakeERP:
    def __init__(self, aging_error: bool = False):
        self.aging_error = aging_error
        self.calls = []

    def iter_items(self, key, params=None, *, page_size=None, max_pages=None):
        params = dict(params or {})
        self.calls.append((key, params))
        data = {
            "products": [{"sku": "SKU-X", "cost": "10", "moq": 10, "procurement_lead_days": 5, "default_carton_qty": 10}],
            "replenishment": [{"sku": "SKU-X", "safety_days": 7}],
            "sales_orders": [
                {"order_time": "2026-11-20 10:00:00", "status_text": "已发货", "item_list": [{"sku": "SKU-X", "quantity": 30}]},
            ],
            "inventory": [
                {"sku": "SKU-X", "warehouse_name": "本地仓", "quantity": 20, "available": 15},
                {"sku": "SKU-X", "warehouse_name": "美国FBA平台仓", "quantity": 10, "available": 8},
            ],
            "supplier_quotes": [
                {"supplier_code": "SUP-1", "sku": "SKU-X", "unit_price": "9.50", "lead_days": 4,
                 "minimum_quantity": 10, "enabled": True, "version": 2, "status": "active",
                 "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
            ],
            "suppliers": [{"supplier_code": "SUP-1", "name": "A", "status_text": "启用"}],
        }
        for row in data.get(key, []):
            if "sku" in params and row.get("sku") != params["sku"]:
                continue
            yield dict(row)

    def query_raw(self, key, params=None):
        self.calls.append((key, dict(params or {})))
        if self.aging_error:
            raise ERPError("inventory-aging 503", status=503, path="/api/v1/inventory-aging")
        return {
            "total": 2,
            "items": [
                {"batch_no": "B1", "sku": "SKU-X", "quantity": 15, "available": 15, "age_days": 400, "bucket": ">365"},
                {"batch_no": "B2", "sku": "SKU-X", "quantity": 8, "available": 8, "age_days": None, "bucket": "待核对", "reason": "缺少库存流水"},
            ],
            "summary": [],
        }


def test_erp_inputs_query_aging_and_degrade_when_aging_fails():
    fake = _FakeERP()
    inp = build_erp_inventory_inputs(fake, sku="SKU-X", as_of=date(2026, 11, 30))
    assert ("inventory_aging", {"sku": "SKU-X", "limit": 100, "offset": 0}) in fake.calls
    res = run_inventory_optimization(inp)
    assert inp.aging_available is True and len(inp.aging_rows) == 2
    assert res.aging.clearance_quantity == Decimal("15")
    assert res.aging.unknown_batches == 1
    assert res.structure.sellable == Decimal("23")
    assert res.turnover.inventory_value == Decimal("230.00")
    assert res.aging.truncated is False

    broken = build_erp_inventory_inputs(_FakeERP(aging_error=True), sku="SKU-X", as_of=date(2026, 11, 30))
    res2 = run_inventory_optimization(broken)
    assert broken.aging_available is False and broken.aging_rows == ()
    assert res2.aging.status == "missing"
    assert "503" in (broken.evidence.get("aging_error") or "")
    assert any(s.action == "verify_aging" for s in res2.suggestions)
