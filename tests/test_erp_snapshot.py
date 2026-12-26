"""ERP 补货数据本地快照（src/adapters/erp_snapshot.py）单测：只读拉取、落盘、离线复跑。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from src.adapters.erp_snapshot import (
    LocalErpSnapshot,
    find_snapshot,
    list_snapshots,
    pull_replenishment_snapshot,
    snapshot_filename,
)
from src.agents.replenishment_inputs import build_erp_inputs


class _FakeERP:
    def __init__(self, data: dict):
        self.data = data
        self.calls: list[tuple[str, dict]] = []

    def iter_items(self, key, params=None, *, page_size=None, max_pages=None):
        params = dict(params or {})
        self.calls.append((key, params))
        for row in self.data.get(key, []):
            if "sku" in params and row.get("sku") != params["sku"]:
                continue
            if "kind" in params and row.get("kind") != params["kind"]:
                continue
            if "date_from" in params and str(row.get("order_time", ""))[:10] < params["date_from"]:
                continue
            if "date_to" in params and str(row.get("order_time", ""))[:10] > params["date_to"]:
                continue
            yield dict(row)


def _fake_data() -> dict:
    return {
        "products": [
            {"sku": "SKU-X", "cost": 10.0, "moq": 10, "procurement_lead_days": 5, "default_carton_qty": 10},
            {"sku": "OTHER", "cost": 1.0, "moq": 1},
        ],
        "replenishment": [
            {"sku": "SKU-X", "safety_days": 7, "created_at": "2026-02-01T00:00:00+00:00"},
            {"sku": "OTHER", "safety_days": 1},
        ],
        "inventory": [
            {"sku": "SKU-X", "warehouse_name": "本地仓", "quantity": 20, "available": 15},
            {"sku": "SKU-X", "warehouse_name": "美国FBA平台仓", "quantity": 10, "available": 8},
            {"sku": "OTHER", "warehouse_name": "本地仓", "quantity": 99, "available": 99},
        ],
        "sales_orders": [
            {"sku": "SKU-X", "order_time": "2026-03-10 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": "SKU-X", "quantity": 30}]},
            {"sku": "SKU-X", "order_time": "2026-03-11 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": "SKU-X", "quantity": 10}, {"sku": "OTHER", "quantity": 1}]},
            {"sku": "OTHER", "order_time": "2026-03-12 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": "OTHER", "quantity": 5}]},
            {"sku": "SKU-X", "order_time": "2025-01-01 10:00:00", "status_text": "已发货",
             "item_list": [{"sku": "SKU-X", "quantity": 9}]},
        ],
        "supplier_quotes": [
            {"supplier_code": "SUP-1", "sku": "SKU-X", "unit_price": "9.50", "lead_days": 4,
             "minimum_quantity": 10, "enabled": True, "version": 2, "status": "effective",
             "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
            {"supplier_code": "SUP-2", "sku": "SKU-X", "unit_price": "8.00", "lead_days": 3,
             "minimum_quantity": 20, "enabled": False, "version": 1, "status": "disabled",
             "valid_from": "2026-01-01", "valid_to": "2026-12-31"},
        ],
        "suppliers": [
            {"supplier_code": "SUP-1", "name": "供应商甲", "status_text": "合作中"},
            {"supplier_code": "SUP-2", "name": "供应商乙", "status_text": "停用"},
        ],
        "sales_policies": [
            {"policy_no": "PR-1", "kind": "promotion", "enabled": True,
             "definition": {"eligible_skus": ["SKU-X"], "valid_from": "2026-03-05", "valid_to": "2026-03-08"}},
            {"policy_no": "R-1", "kind": "rule", "enabled": True, "definition": {}},
        ],
        "inventory_aging": [
            {"sku": "SKU-X", "bucket": "0-30", "quantity": 15},
            {"sku": "OTHER", "bucket": "0-30", "quantity": 9},
        ],
        "shipments": [
            {"shipment_id": "SHP-1", "shipment_name": "补货 SKU-X", "expected_arrival_date": "2026-03-20"},
        ],
        "purchase_orders": [
            {"order_sn": "PO-1", "supplier_name": "SUP-1", "status_text": "已完成",
             "item_list": [{"sku": "SKU-X", "quantity": 10, "price": 9.5}]},
            {"order_sn": "PO-2", "supplier_name": "SUP-2", "status_text": "已完成",
             "item_list": [{"sku": "OTHER", "quantity": 5, "price": 1.0}]},
        ],
    }


def test_pull_snapshot_only_reads_allowed_datasets_and_filters_orders(tmp_path):
    erp = _FakeERP(_fake_data())
    result = pull_replenishment_snapshot(erp, sku="SKU-X", as_of=date(2026, 3, 31), snapshot_dir=tmp_path)
    path = Path(result["path"])
    assert path.exists() and path.name == snapshot_filename("SKU-X", "2026-03-31")
    meta = result["meta"]
    assert meta["sku"] == "SKU-X" and meta["as_of"] == "2026-03-31"
    assert meta["sales_window"] == ["2026-03-02", "2026-03-31"]
    assert meta["sales_orders_scanned"] == 3  # 窗口内 3 单（窗口外的 2025 单未扫描）
    assert meta["sales_orders_kept"] == 2  # 仅保留 item_list 含 SKU-X 的订单
    assert meta["datasets"]["shipments"] == 0 and meta["include_shipments"] is False
    called = {k for k, _ in erp.calls}
    assert called == {
        "sales_orders", "products", "replenishment", "inventory",
        "supplier_quotes", "suppliers", "sales_policies", "inventory_aging", "purchase_orders",
    }
    # 历史采购单按 item_list.sku 过滤后保留
    assert meta["purchase_orders_scanned"] == 2 and meta["purchase_orders_kept"] == 1
    assert meta["datasets"]["purchase_orders"] == 1
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["meta"]["kind"] == "erp_replenishment_snapshot"
    assert all(
        any(it["sku"] == "SKU-X" for it in row["item_list"]) for row in payload["data"]["sales_orders"]
    )
    # 凭据/Token 不落盘
    raw = path.read_text(encoding="utf-8")
    assert "SUP-1" in raw and "token" not in raw.lower()


def test_snapshot_include_shipments_and_list_find(tmp_path):
    erp = _FakeERP(_fake_data())
    pull_replenishment_snapshot(erp, sku="SKU-X", as_of="2026-03-31", snapshot_dir=tmp_path, include_shipments=True)
    snaps = list_snapshots(tmp_path)
    assert len(snaps) == 1 and snaps[0]["sku"] == "SKU-X" and snaps[0]["as_of"] == "2026-03-31"
    assert snaps[0]["meta"]["datasets"]["shipments"] == 1
    assert find_snapshot("SKU-X", "2026-03-31", tmp_path) is not None
    assert find_snapshot("SKU-X", "2026-04-01", tmp_path) is None
    assert find_snapshot(None, None, tmp_path) is not None
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert len(list_snapshots(tmp_path)) == 1


def test_local_snapshot_adapter_filters_and_offline_build_inputs(tmp_path):
    erp = _FakeERP(_fake_data())
    info = pull_replenishment_snapshot(erp, sku="SKU-X", as_of=date(2026, 3, 31), snapshot_dir=tmp_path)
    snap = LocalErpSnapshot.from_file(info["path"])
    assert snap.sku == "SKU-X" and snap.as_of == date(2026, 3, 31)

    # iter_items 过滤
    assert len(list(snap.iter_items("products", {"sku": "SKU-X"}))) == 1
    assert len(list(snap.iter_items("sales_policies", {"kind": "promotion"}))) == 1
    orders = list(snap.iter_items("sales_orders", {"date_from": "2026-03-11", "date_to": "2026-03-31"}))
    assert len(orders) == 1 and orders[0]["order_time"].startswith("2026-03-11")
    # query_raw 分页与 total
    raw = snap.query_raw("inventory_aging", {"sku": "SKU-X", "limit": 1, "offset": 0})
    assert raw["total"] == 1 and len(raw["items"]) == 1

    # 离线构建补货输入（不再访问任何 ERP 对象；snapshot 自带 促销窗口/报价/库存/销量）
    inputs = build_erp_inputs(snap, sku="SKU-X", as_of=date(2026, 3, 31), budget_limit="10000")
    assert inputs.inventory.on_hand == 15 and inputs.inventory.fba == 8
    assert inputs.sales_windows[-1].net_units == 40
    assert [o.compliance for o in inputs.offers] == ["ok"]  # SUP-1 合作中视为在用；SUP-2 已禁用剔除
    assert inputs.lead_days == 5 and inputs.safety_days == 7 and inputs.unit_cost == 10
    assert inputs.evidence["activity_calendar_status"] == "ok"  # 命中 SKU-X 促销窗口


def test_local_snapshot_rejects_invalid_file(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text(json.dumps({"meta": {"kind": "other"}, "data": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        LocalErpSnapshot.from_file(bad)


def test_snapshot_supplements_are_marked_and_applied(tmp_path):
    erp = _FakeERP(_fake_data())
    supplements = [
        {
            "op": "add", "dataset": "inventory",
            "row": {"sku": "SKU-X", "warehouse_name": "美国FBA平台仓（演示补充）", "quantity": 30, "available": 28},
            "reason": "补 FBA 仓库存",
        },
        {
            "op": "update", "dataset": "suppliers",
            "match": {"supplier_code": "SUP-2"},
            "set": {"status_text": "启用"},
            "reason": "补供应商状态",
        },
    ]
    res = pull_replenishment_snapshot(
        erp, sku="SKU-X", as_of=date(2026, 3, 31), snapshot_dir=tmp_path, supplements=supplements
    )
    meta = res["meta"]
    assert meta["origin"] == "erp_snapshot+local_supplement" and meta["supplemented"] is True
    assert len(meta["supplements"]) == 2
    assert meta["supplements"][0]["basis"] == "本地演示补充（非 ERP 实测）"
    assert any("非 ERP 实测" in n for n in meta["notes"])

    payload = json.loads(Path(res["path"]).read_text(encoding="utf-8"))
    added = [r for r in payload["data"]["inventory"] if r.get("supplement")]
    assert len(added) == 1 and added[0]["available"] == 28
    updated = [r for r in payload["data"]["suppliers"] if r.get("supplier_code") == "SUP-2"]
    assert updated and updated[0]["status_text"] == "启用" and updated[0]["supplement"] is True
    # 未补充的行不被打标
    assert all("supplement" not in r for r in payload["data"]["products"])

    # 离线快照读取时补充项生效：新增 FBA 行参与库存聚合
    snap = LocalErpSnapshot(payload)
    inputs = build_erp_inputs(snap, sku="SKU-X", as_of=date(2026, 3, 31), budget_limit="10000")
    assert inputs.inventory.fba == 8 + 28
    # SUP-2 报价在 ERP 原始数据中 enabled=False，仍被剔除；供应商状态补充不影响报价启用判断
    assert [(o.supplier_code, o.compliance) for o in inputs.offers] == [("SUP-1", "ok")]


def test_snapshot_supplement_invalid_ops_raise(tmp_path):
    erp = _FakeERP(_fake_data())
    with pytest.raises(ValueError):
        pull_replenishment_snapshot(
            erp, sku="SKU-X", as_of=date(2026, 3, 31), snapshot_dir=tmp_path,
            supplements=[{"op": "update", "dataset": "suppliers", "match": {"supplier_code": "NOPE"}, "set": {"status_text": "启用"}}],
        )
    with pytest.raises(ValueError):
        pull_replenishment_snapshot(
            erp, sku="SKU-X", as_of=date(2026, 3, 31), snapshot_dir=tmp_path,
            supplements=[{"op": "delete", "dataset": "inventory"}],
        )
