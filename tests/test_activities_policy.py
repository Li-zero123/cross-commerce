"""活动日历数据源（FR-019 活动峰值剔除）与策略版本持久化（FR-039）测试。"""
import json
from datetime import date
from decimal import Decimal

from src.agents.replenishment import ReplenishmentAgent
from src.agents.replenishment_inputs import (
    _daily_units_from_orders,
    _sales_windows_from_orders,
    build_erp_inputs,
    build_golden_inputs,
)
from src.config import GOLDEN_DIR
from src.control.approvals import ApprovalMachine
from src.control.ledger import ActionLedger
from src.control.policy import PolicyRegistry, PolicyVersion
from src.repositories.memory import GoldenJsonStore
from src.repositories.state_store import JsonStateStore
from src.rules.activities import (
    ActivityWindow,
    load_activity_calendar,
    uncovered_promo_spikes,
    window_for,
)
from src.rules.forecast import ForecastAnomaly

SKU = "SKU-X"


def _write_calendar(tmp_path, payload):
    path = tmp_path / "promotions.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class _FakeActivityERP:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def iter_items(self, key, params=None, *, max_pages=1):
        self.calls.append((key, dict(params or {})))
        for row in self.data.get(key, []):
            if key == "sales_orders":
                if "date_from" in (params or {}) and str(row.get("order_time", ""))[:10] < params["date_from"]:
                    continue
                if "date_to" in (params or {}) and str(row.get("order_time", ""))[:10] > params["date_to"]:
                    continue
            elif params and any(
                k not in ("limit", "offset", "date_from", "date_to")
                and row.get(k) is not None and str(row.get(k)) != str(v)
                for k, v in params.items()
            ):
                continue
            yield dict(row)


# ---------------------------------------------------------------- 数据源
def test_activity_calendar_missing_empty_error_and_valid(tmp_path):
    missing = load_activity_calendar(tmp_path / "nope.json", sku=SKU)
    assert missing.status == "missing" and missing.windows == ()
    assert "未剔除" in missing.note

    broken = tmp_path / "broken.json"
    broken.write_text("{bad json", encoding="utf-8")
    err = load_activity_calendar(broken, sku=SKU)
    assert err.status == "error" and err.windows == ()

    empty = _write_calendar(tmp_path, {"items": []})
    assert load_activity_calendar(empty, sku=SKU).status == "empty"

    path = _write_calendar(
        tmp_path,
        {
            "items": [
                {"sku": SKU, "start_date": "2026-11-20", "end_date": "2026-11-21", "label": "黑五秒杀", "source": "运营活动日历"},
                {"sku": "OTHER", "start_date": "2026-11-20", "end_date": "2026-11-20", "label": "别的SKU"},
                {"sku": SKU, "start_date": "2026-11-30", "end_date": "2026-11-20", "label": "非法区间"},
                {"sku": "", "start_date": "2026-11-20", "end_date": "2026-11-20"},
            ]
        },
    )
    cal = load_activity_calendar(path, sku=SKU)
    assert cal.status == "ok" and len(cal.windows) == 1
    assert cal.skipped_invalid == 2
    w = cal.windows[0]
    assert w.label == "黑五秒杀" and w.source == "运营活动日历"
    assert "黑五秒杀" in w.text and "2026-11-20~2026-11-21" in w.text
    assert window_for(date(2026, 11, 20), SKU, cal.windows) == w
    assert window_for(date(2026, 11, 21), SKU, cal.windows) == w
    assert window_for(date(2026, 11, 22), SKU, cal.windows) is None
    assert window_for(date(2026, 11, 20), "OTHER", cal.windows) is None


def test_uncovered_promo_spike_detection():
    windows = (ActivityWindow(sku=SKU, start_date=date(2026, 11, 20), end_date=date(2026, 11, 21), label="秒杀"),)
    covered = ForecastAnomaly("suspected_promo_spike", "2026-11-20", "2026-11-20", "9 件", "测试")
    outside = ForecastAnomaly("suspected_promo_spike", "2026-11-25", "2026-11-25", "9 件", "测试")
    stockout = ForecastAnomaly("suspected_stockout", "2026-11-01", "2026-11-03", "0 件", "测试")
    uncovered = uncovered_promo_spikes([covered, outside, stockout], SKU, windows)
    assert uncovered == (outside,)
    assert uncovered_promo_spikes([covered, stockout], SKU, windows) == ()


# ---------------------------------------------------------------- 剔除逻辑
def test_sales_windows_and_daily_units_exclude_activity_orders():
    orders = [
        {"order_sn": "O-1", "order_time": "2026-11-20T10:00:00", "status_text": "已发货",
         "item_list": [{"sku": SKU, "quantity": 30}]},  # 活动窗口内 → 剔除
        {"order_sn": "O-2", "order_time": "2026-11-22T10:00:00", "status_text": "已发货",
         "item_list": [{"sku": SKU, "quantity": 6}]},
        {"order_sn": "O-3", "order_time": "2026-11-23T10:00:00", "status_text": "已取消",
         "item_list": [{"sku": SKU, "quantity": 99}]},  # 取消 → 剔除
    ]
    windows = (ActivityWindow(sku=SKU, start_date=date(2026, 11, 20), end_date=date(2026, 11, 20), label="秒杀"),)
    as_of = date(2026, 11, 30)

    baseline = {w.days: w.net_units for w in _sales_windows_from_orders(orders, SKU, as_of, (7, 30))}
    assert baseline == {7: None, 30: 36}  # 无活动日历：仅剔除取消；7 天窗口内无订单 → 缺失

    stats = {"order_sns": set(), "units": 0}
    adjusted = {
        w.days: w.net_units
        for w in _sales_windows_from_orders(
            orders, SKU, as_of, (7, 30), activity_windows=windows, excluded=stats
        )
    }
    assert adjusted == {7: None, 30: 6}  # 30 天窗口剔除 30 件活动峰值
    assert len(stats["order_sns"]) == 1 and stats["units"] == 30

    daily_with = dict(_daily_units_from_orders(orders, SKU, as_of, 30, activity_windows=windows))
    assert daily_with["2026-11-20"] == 0 and daily_with["2026-11-22"] == 6 and daily_with["2026-11-23"] == 0
    daily_without = dict(_daily_units_from_orders(orders, SKU, as_of, 30))
    assert daily_without["2026-11-20"] == 30


def test_erp_inputs_apply_activity_calendar_and_record_evidence(tmp_path):
    path = _write_calendar(
        tmp_path,
        {"items": [{"sku": SKU, "start_date": "2026-11-20", "end_date": "2026-11-20",
                    "label": "黑五秒杀", "source": "运营活动日历"}]},
    )
    fake = _FakeActivityERP({
        "products": [{"sku": SKU, "cost": "10", "moq": 10, "procurement_lead_days": 5, "default_carton_qty": 10}],
        "replenishment": [{"sku": SKU, "safety_days": 7}],
        "sales_orders": [
            {"order_sn": "O-1", "order_time": "2026-11-20 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": SKU, "quantity": 30}]},
            {"order_sn": "O-2", "order_time": "2026-11-22 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": SKU, "quantity": 6}]},
        ],
        "inventory": [{"sku": SKU, "warehouse_name": "本地仓", "quantity": 20, "available": 15}],
        "supplier_quotes": [
            {"supplier_code": "SUP-1", "sku": SKU, "unit_price": "9.50", "lead_days": 4,
             "minimum_quantity": 10, "enabled": True, "version": 1, "status": "active",
             "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        ],
        "suppliers": [{"supplier_code": "SUP-1", "name": "A", "status_text": "启用"}],
    })
    inp = build_erp_inputs(fake, sku=SKU, as_of=date(2026, 11, 30), budget_limit="10000", activities_file=path)
    longest = max(inp.sales_windows, key=lambda w: w.days)
    assert longest.net_units == 6  # 活动峰值 30 件被剔除
    assert len(inp.activity_windows) == 1
    assert inp.evidence["activity_calendar_status"] == "ok"
    assert inp.evidence["activity_excluded_orders"] == 1
    assert inp.evidence["activity_excluded_units"] == 30
    assert any("黑五秒杀" in w for w in inp.evidence["activity_windows"])
    assert inp.supplier_master_codes == ("SUP-1",)
    assert inp.evidence["supplier_master_source"] == "erp_suppliers"

    # 未配置活动日历（路径不存在）→ 不剔除并在证据标注
    no_cal = build_erp_inputs(
        fake, sku=SKU, as_of=date(2026, 11, 30), budget_limit="10000",
        activities_file=tmp_path / "missing.json",
    )
    assert max(no_cal.sales_windows, key=lambda w: w.days).net_units == 36
    assert no_cal.evidence["activity_calendar_status"] == "missing"
    assert "未剔除" in no_cal.evidence["activity_calendar_note"]


def test_golden_inputs_carry_supplier_master_and_activity_default():
    inp = build_golden_inputs(GoldenJsonStore(GOLDEN_DIR), sku="DRS-RD-S", as_of=date(2026, 12, 29))
    assert set(inp.supplier_master_codes) >= {"SUP-A", "SUP-B"}
    assert inp.evidence["supplier_master_source"] == "golden_suppliers"
    # 默认活动日历为空日历（data/activities/promotions.json items=[]）→ 显式标注未剔除
    assert inp.evidence["activity_calendar_status"] in ("empty", "ok")
    assert inp.evidence["activity_excluded_orders"] == 0


def test_agent_marks_uncovered_suspected_promo_spikes():
    from dataclasses import replace

    from src.agents.replenishment_inputs import build_demo_inputs

    agent = ReplenishmentAgent(
        ledger=ActionLedger(), approvals=ApprovalMachine(), drafts=None,
    )
    daily = tuple((f"2026-03-{d:02d}", 1) for d in range(2, 31)) + (("2026-03-31", 20),)
    inp = replace(build_demo_inputs(), daily_units=daily, activity_windows=())
    run = agent.run(inp, idempotency_key="K-PROMO-UNCOVERED")
    spikes = [a for a in run.forecast.anomalies if a.kind == "suspected_promo_spike"]
    assert len(spikes) == 1
    assert run.evidence["suspected_promo_spikes_uncovered"] == 1

    covered = replace(
        build_demo_inputs(), daily_units=daily,
        activity_windows=(ActivityWindow(sku="TEE-RD-S", start_date=date(2026, 3, 31), end_date=date(2026, 3, 31), label="秒杀"),),
    )
    run2 = agent.run(covered, idempotency_key="K-PROMO-COVERED")
    assert "suspected_promo_spikes_uncovered" not in run2.evidence


# ---------------------------------------------------------------- 策略版本持久化
def test_policy_registry_persists_versions_and_active_across_restarts(tmp_path):
    store = JsonStateStore(tmp_path)
    ledger = ActionLedger(store=store)
    reg1 = PolicyRegistry(store=store, ledger=ledger)
    assert reg1.versions() == ("v1",) and reg1.active_version == "v1"
    reg1.register(PolicyVersion(version="v2-strict", auto_below=Decimal("2000")), activate=False)
    reg1.activate("v2-strict")
    reg1.rollback("v1")
    assert reg1.active_version == "v1"

    store2 = JsonStateStore(tmp_path)
    reg2 = PolicyRegistry(store=store2, ledger=ActionLedger(store=store2))
    assert reg2.versions() == ("v1", "v2-strict")
    assert reg2.active_version == "v1"  # 激活/回滚结果跨重启保留
    assert reg2.get("v2-strict").auto_below == Decimal("2000")
    assert reg2.classify("2808", "v2-strict").route.value == "approval"  # 2808 >= 2000
    reg2.activate("v2-strict")
    assert PolicyRegistry(store=JsonStateStore(tmp_path)).active_version == "v2-strict"

    audit = ActionLedger(store=JsonStateStore(tmp_path)).all_records()
    policy_events = [r for r in audit if r.action_type == "policy_version"]
    assert [r.result for r in policy_events] == [
        "policy_registered", "policy_activated", "policy_activated", "policy_activated",
    ]
    assert policy_events[0].target == "v2-strict" and policy_events[0].policy_version == "v2-strict"
    assert policy_events[1].detail["previous"] == "v1" and policy_events[1].detail["active_version"] == "v2-strict"


def test_policy_registry_recovers_from_corrupted_persisted_state(tmp_path):
    store = JsonStateStore(tmp_path)
    (tmp_path / "policies.json").write_text("{broken", encoding="utf-8")
    reg = PolicyRegistry(store=store)
    assert reg.versions() == ("v1",) and reg.active_version == "v1"

    store.save_policy_state({
        "active_version": "v9-missing",
        "versions": [
            {"version": "v1", "auto_below": "10000", "multi_above": "500000",
             "approvers_approval": ["采购经理"], "approvers_multi": ["采购经理", "财务", "负责人"]},
            {"version": "bad", "auto_below": "500", "multi_above": "100"},  # auto >= multi → 跳过
        ],
    })
    reg2 = PolicyRegistry(store=store)
    assert reg2.versions() == ("v1",) and reg2.active_version == "v1"  # 激活版本缺失回退到首个有效版本


# ------------------------------------------------- ERP 促销策略活动日历（sales-policies?kind=promotion）
def test_load_erp_promotion_calendar_parses_enabled_sku_windows_and_errors(tmp_path):
    from src.rules.activities import combine_activity_calendars, load_erp_promotion_calendar

    fake = _FakeActivityERP({
        "sales_policies": [
            {"kind": "promotion", "policy_no": "PR-1", "name": "九月精选优惠", "version": 3, "enabled": True,
             "definition": {"valid_from": "2026-11-20", "valid_to": "2026-11-21",
                            "eligible_skus": ["SKU-X", "OTH"]}},
            {"kind": "promotion", "policy_no": "PR-2", "name": "停用活动", "version": 1, "enabled": False,
             "definition": {"valid_from": "2026-11-25", "valid_to": "2026-11-26", "eligible_skus": ["SKU-X"]}},
            {"kind": "promotion", "policy_no": "PR-3", "name": "别的 SKU", "version": 1, "enabled": True,
             "definition": {"valid_from": "2026-11-20", "valid_to": "2026-11-21", "eligible_skus": ["OTHER"]}},
            {"kind": "promotion", "policy_no": "PR-BAD", "name": "缺字段", "version": 1, "enabled": True,
             "definition": {"valid_from": "2026-11-20"}},
        ],
    })
    cal = load_erp_promotion_calendar(fake, sku=SKU)
    assert cal.status == "ok" and len(cal.windows) == 1
    w = cal.windows[0]
    assert w.start_date.isoformat() == "2026-11-20" and w.end_date.isoformat() == "2026-11-21"
    assert "九月精选优惠" in w.label and "PR-1" in w.label and "PR-1" in w.source
    assert cal.skipped_invalid == 1

    only_bad = _FakeActivityERP({
        "sales_policies": [
            {"kind": "promotion", "policy_no": "PR-X", "name": "无日期", "enabled": True,
             "definition": {"eligible_skus": [SKU]}},
        ],
    })
    empty_cal = load_erp_promotion_calendar(only_bad, sku=SKU)
    assert empty_cal.status == "empty" and empty_cal.windows == ()
    assert "未剔除" in empty_cal.note

    class BrokenERP:
        def iter_items(self, key, params=None, *, max_pages=1):
            raise RuntimeError("sales-policies down")

    err = load_erp_promotion_calendar(BrokenERP(), sku=SKU)
    assert err.status == "error" and err.windows == () and "sales-policies down" in err.note

    local_missing = load_activity_calendar(tmp_path / "nope.json", sku=SKU)
    combined = combine_activity_calendars(local_missing, cal)
    assert combined.status == "ok" and len(combined.windows) == 1
    assert "本地活动日历" in combined.note and "ERP 促销策略" in combined.note
    # 本地不存在 + ERP 无窗口 → 保留 missing 并在说明中标注未剔除
    combined_none = combine_activity_calendars(local_missing, empty_cal)
    assert combined_none.status == "missing" and combined_none.windows == ()
    assert "未剔除" in combined_none.note


def test_erp_inputs_apply_erp_promotion_window_when_local_calendar_absent(tmp_path):
    fake = _FakeActivityERP({
        "products": [{"sku": SKU, "cost": "10", "moq": 10, "procurement_lead_days": 5, "default_carton_qty": 10}],
        "replenishment": [{"sku": SKU, "safety_days": 7}],
        "sales_policies": [
            {"kind": "promotion", "policy_no": "PR-1", "name": "ERP 秒杀", "version": 1, "enabled": True,
             "definition": {"valid_from": "2026-11-20", "valid_to": "2026-11-20",
                            "eligible_skus": [SKU]}},
        ],
        "sales_orders": [
            {"order_sn": "O-1", "order_time": "2026-11-20 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": SKU, "quantity": 30}]},
            {"order_sn": "O-2", "order_time": "2026-11-22 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": SKU, "quantity": 6}]},
        ],
        "inventory": [{"sku": SKU, "warehouse_name": "本地仓", "quantity": 20, "available": 15}],
        "supplier_quotes": [
            {"supplier_code": "SUP-1", "sku": SKU, "unit_price": "9.50", "lead_days": 4,
             "minimum_quantity": 10, "enabled": True, "version": 1, "status": "active"},
        ],
        "suppliers": [{"supplier_code": "SUP-1", "name": "A", "status_text": "启用"}],
    })
    inp = build_erp_inputs(
        fake, sku=SKU, as_of=date(2026, 11, 30), budget_limit="10000",
        activities_file=tmp_path / "missing.json",
    )
    longest = max(inp.sales_windows, key=lambda w: w.days)
    assert longest.net_units == 6  # ERP 促销窗口 11-20 剔除 30 件
    assert inp.evidence["activity_calendar_status"] == "ok"
    assert inp.evidence["activity_calendar_local_status"] == "missing"
    assert inp.evidence["activity_calendar_erp_status"] == "ok"
    assert inp.evidence["activity_excluded_units"] == 30
    assert any("ERP 秒杀" in w for w in inp.evidence["erp_promotion_windows"])
    assert any("ERP 秒杀" in w for w in inp.evidence["activity_windows"])
