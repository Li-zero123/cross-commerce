"""ERP 补货/库存数据本地快照：从真实 ERP 只读拉取所需数据集并落盘，可离线复跑。

用途：真实 ERP 的促销/报价/销量随日期变化且查询慢，把一次补货/库存分析所需的
最小数据集（商品、补货规则、库存、30 天销量订单、报价、供应商、促销策略、账龄）
拉取为本地 JSON 快照；之后「本地 ERP 快照（离线）」数据源直接读取该快照，
不访问网络、不改变任何 ERP 数据。

约束：
- 只调用只读 GET（通过既有 ERPAdapter.iter_items / query_raw）；
- 快照保存原始记录（销量订单仅保留 item_list 含目标 SKU 的订单以控制体积）；
- 不写入凭据/Token；meta 仅记录时间、SKU、观察日、数据集计数与拉取参数。
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_SNAPSHOT_DIR = Path(__file__).resolve().parents[2] / "data" / "erp_snapshots"
SNAPSHOT_KIND = "erp_replenishment_snapshot"
SNAPSHOT_VERSION = 1
DEFAULT_SALES_DAYS = 30

# 拉取的只读接口（契约 key）与分页上限
DATASET_MAX_PAGES: dict[str, int] = {
    "products": 5,
    "replenishment": 10,
    "inventory": 20,
    "sales_orders": 100,
    "supplier_quotes": 20,
    "suppliers": 20,
    "sales_policies": 5,
    "inventory_aging": 20,
    "shipments": 5,
}


def _coerce_day(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError("缺少观察日 as_of")
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"观察日格式应为 YYYY-MM-DD：{text!r}") from exc


def _safe_name(sku: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(sku or "").strip()) or "SKU"


def snapshot_filename(sku: str, as_of: date | str) -> str:
    return f"{_safe_name(sku)}_{_coerce_day(as_of).isoformat()}.json"


def snapshot_path(sku: str, as_of: date | str, snapshot_dir: Path | str | None = None) -> Path:
    base = Path(snapshot_dir) if snapshot_dir is not None else DEFAULT_SNAPSHOT_DIR
    return base / snapshot_filename(sku, as_of)


def _iter_rows(erp: Any, key: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    rows = erp.iter_items(key, dict(params) if params else None, max_pages=DATASET_MAX_PAGES.get(key, 20))
    return [dict(r) for r in rows]


SUPPLEMENT_BASIS = "本地演示补充（非 ERP 实测）"


def apply_snapshot_supplements(
    payload: dict[str, Any], supplements: Sequence[Mapping[str, Any]] | None
) -> dict[str, Any]:
    """对拉取到的 ERP 快照应用显式声明的本地补充项（演示用，meta 逐项留痕）。

    每个补充项为 {"op": "add"|"update", "dataset": ..., "reason": ...}：
    - add：{"row": {...}} 追加到 data[dataset]，行内标记 supplement=true；
    - update：{"match": {...}, "set": {...}} 按字段等值命中并更新，行内标记 supplement=true。
    补充不改变原始 ERP 记录语义，只在 meta.supplements 记录原因与非实测口径。
    """
    meta = payload.setdefault("meta", {})
    data = payload.setdefault("data", {})
    meta.setdefault("origin", "erp_snapshot")
    meta.setdefault("supplemented", False)
    applied: list[dict[str, Any]] = list(meta.get("supplements") or [])
    for raw in supplements or []:
        spec = dict(raw)
        op = str(spec.get("op") or "add").lower()
        dataset = str(spec.get("dataset") or "")
        if not dataset:
            raise ValueError("补充项缺少 dataset")
        reason = str(spec.get("reason") or "")
        if op == "add":
            row = dict(spec.get("row") or {})
            if not row:
                raise ValueError(f"补充项 add 缺少 row：{dataset}")
            row["supplement"] = True
            data.setdefault(dataset, []).append(row)
            applied.append({
                "op": "add", "dataset": dataset, "row": row,
                "reason": reason, "basis": SUPPLEMENT_BASIS,
            })
        elif op == "update":
            match = dict(spec.get("match") or {})
            changes = dict(spec.get("set") or {})
            if not match or not changes:
                raise ValueError(f"补充项 update 需要 match 与 set：{dataset}")
            rows = [
                r for r in data.get(dataset, [])
                if isinstance(r, Mapping) and all(str(r.get(k)) == str(v) for k, v in match.items())
            ]
            if not rows:
                raise ValueError(f"补充项 update 未命中任何记录：{dataset} {match}")
            for row in rows:
                row.update(changes)
                row["supplement"] = True
            applied.append({
                "op": "update", "dataset": dataset, "match": match, "set": changes,
                "reason": reason, "basis": SUPPLEMENT_BASIS,
            })
        else:
            raise ValueError(f"不支持的补充操作：{op}")
    if supplements:
        meta["origin"] = "erp_snapshot+local_supplement"
        meta["supplemented"] = True
        meta["supplements"] = applied
        meta["datasets"] = {k: len(v) for k, v in data.items() if isinstance(v, list)}
        notes = list(meta.get("notes") or [])
        notes.append("含本地演示补充字段（supplement=true）：非 ERP 实测，仅用于离线演示；原始 ERP 记录未被改写来源")
        meta["notes"] = notes
    return payload


def pull_replenishment_snapshot(
    erp: Any,
    *,
    sku: str,
    as_of: date | str,
    snapshot_dir: Path | str | None = None,
    sales_days: int = DEFAULT_SALES_DAYS,
    include_shipments: bool = False,
    supplements: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """从 ERP 只读拉取补货/库存所需数据并保存为本地快照 JSON，返回 meta 与路径。

    supplements 为可选的本地演示补充项（见 apply_snapshot_supplements）；仅在落盘前应用并逐项留痕。
    """
    sku_clean = str(sku or "").strip()
    if not sku_clean:
        raise ValueError("缺少 SKU")
    day = _coerce_day(as_of)
    if sales_days <= 0:
        raise ValueError("sales_days 必须 > 0")
    start = day - timedelta(days=sales_days - 1)

    scanned = _iter_rows(erp, "sales_orders", {"date_from": start.isoformat(), "date_to": day.isoformat()})
    kept_orders = [
        row for row in scanned
        if any(str(it.get("sku") or "") == sku_clean for it in (row.get("item_list") or []) if isinstance(it, Mapping))
    ]

    # 历史采购单：ERP 采购单按 item_list.sku 匹配目标 SKU 后保留（供到货/成本回溯）
    purchase_orders_scanned = _iter_rows(erp, "purchase_orders", {})
    purchase_orders = [
        row for row in purchase_orders_scanned
        if any(str(it.get("sku") or "") == sku_clean for it in (row.get("item_list") or []) if isinstance(it, Mapping))
    ]

    data: dict[str, list[dict[str, Any]]] = {
        "products": _iter_rows(erp, "products", {"sku": sku_clean}),
        "replenishment": _iter_rows(erp, "replenishment", {"sku": sku_clean}),
        "inventory": _iter_rows(erp, "inventory", {"sku": sku_clean}),
        "sales_orders": kept_orders,
        "supplier_quotes": _iter_rows(erp, "supplier_quotes", {"sku": sku_clean}),
        "suppliers": _iter_rows(erp, "suppliers"),
        "sales_policies": _iter_rows(erp, "sales_policies", {"kind": "promotion"}),
        "inventory_aging": _iter_rows(erp, "inventory_aging", {"sku": sku_clean}),
        "purchase_orders": purchase_orders,
        "shipments": _iter_rows(erp, "shipments") if include_shipments else [],
    }

    meta = {
        "kind": SNAPSHOT_KIND,
        "version": SNAPSHOT_VERSION,
        "sku": sku_clean,
        "as_of": day.isoformat(),
        "sales_days": int(sales_days),
        "sales_window": [start.isoformat(), day.isoformat()],
        "pulled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "ERP 只读 GET",
        "datasets": {k: len(v) for k, v in data.items()},
        "sales_orders_scanned": len(scanned),
        "sales_orders_kept": len(kept_orders),
        "sales_orders_filter": "仅保留 item_list 含目标 SKU 的订单（其余订单不参与该 SKU 计算）",
        "purchase_orders_scanned": len(purchase_orders_scanned),
        "purchase_orders_kept": len(purchase_orders),
        "include_shipments": bool(include_shipments),
        "notes": [
            "原始资料仅来自 ERP 只读接口；缺失字段保持缺失，不补 0 / 不编造",
            "时间过滤按快照 as_of 评估：报价有效期以 valid_from/valid_to 与 as_of 判定",
        ],
    }
    out_path = snapshot_path(sku_clean, day, snapshot_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    meta["origin"] = "erp_snapshot"
    meta["supplemented"] = False
    payload = {"meta": meta, "data": data}
    if supplements:
        payload = apply_snapshot_supplements(payload, supplements)
        meta = payload["meta"]
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(out_path), "meta": meta}


def list_snapshots(snapshot_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """列出本地 ERP 快照（按 as_of / SKU 排序），忽略无法解析或非快照 JSON。"""
    base = Path(snapshot_dir) if snapshot_dir is not None else DEFAULT_SNAPSHOT_DIR
    if not base.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(base.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        meta = payload.get("meta") if isinstance(payload, dict) else None
        if not isinstance(meta, dict) or meta.get("kind") != SNAPSHOT_KIND:
            continue
        items.append({"path": path, "sku": str(meta.get("sku") or ""), "as_of": str(meta.get("as_of") or ""), "meta": meta})
    return items


def load_snapshot(path: Path | str) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
        raise ValueError(f"非法快照文件：{path}")
    if payload["meta"].get("kind") != SNAPSHOT_KIND:
        raise ValueError(f"非 ERP 补货快照：{path}")
    return payload


def find_snapshot(
    sku: str | None = None,
    as_of: date | str | None = None,
    snapshot_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """按 SKU / as_of 精确查找快照（两者都为空时返回最近一份）。"""
    snapshots = list_snapshots(snapshot_dir)
    sku_text = str(sku or "").strip()
    day_text = _coerce_day(as_of).isoformat() if as_of else ""
    matched = [
        s for s in snapshots
        if (not sku_text or s["sku"] == sku_text) and (not day_text or s["as_of"] == day_text)
    ]
    if not matched:
        return None
    matched.sort(key=lambda s: (s["as_of"], s["meta"].get("pulled_at") or ""), reverse=True)
    return matched[0]


class LocalErpSnapshot:
    """把快照 JSON 适配成 build_erp_inputs / 库存优化所需的只读 ERP 访问接口。"""

    def __init__(self, payload: Mapping[str, Any], *, path: Path | str | None = None) -> None:
        meta = payload.get("meta")
        data = payload.get("data")
        if not isinstance(meta, Mapping) or not isinstance(data, Mapping):
            raise ValueError("快照结构缺少 meta/data")
        self.payload = dict(payload)
        self.meta = dict(meta)
        self.data = {str(k): [dict(r) for r in v if isinstance(r, Mapping)] for k, v in data.items() if isinstance(v, list)}
        self.path = str(path) if path is not None else None
        self.sku = str(meta.get("sku") or "")
        self.as_of = _coerce_day(meta.get("as_of"))
        self.pulled_at = str(meta.get("pulled_at") or "")

    @classmethod
    def from_file(cls, path: Path | str) -> "LocalErpSnapshot":
        return cls(load_snapshot(path), path=path)

    def _filter(self, key: str, params: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        rows = self.data.get(key, [])
        p = {k: v for k, v in (params or {}).items() if v is not None}
        out: list[dict[str, Any]] = []
        for row in rows:
            if "sku" in p and str(row.get("sku") or "") != str(p["sku"]):
                continue
            if "kind" in p and str(row.get("kind") or "") != str(p["kind"]):
                continue
            if key == "sales_orders":
                ot = str(row.get("order_time") or row.get("created_at") or "")[:10]
                if "date_from" in p and ot and ot < str(p["date_from"])[:10]:
                    continue
                if "date_to" in p and ot and ot > str(p["date_to"])[:10]:
                    continue
                ids = p.get("ids")
                if ids:
                    wanted = {str(x) for x in str(ids).split(",") if str(x).strip()}
                    if str(row.get("id")) not in wanted and str(row.get("order_sn")) not in wanted:
                        continue
            out.append(dict(row))
        offset = int(p.get("offset") or 0)
        if offset > 0:
            out = out[offset:]
        limit = p.get("limit")
        if limit is not None:
            try:
                out = out[: max(0, int(limit))]
            except (TypeError, ValueError):
                pass
        return out

    def iter_items(
        self,
        key: str,
        params: Mapping[str, Any] | None = None,
        *,
        page_size: int | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        # max_pages/page_size 仅为接口兼容；快照已按上限完整落盘
        _ = (page_size, max_pages)
        return iter(self._filter(key, params))

    def query_raw(self, key: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        limit = p.pop("limit", None)
        offset = int(p.pop("offset", 0) or 0)
        full = self._filter(key, p)
        sliced = full[offset:]
        if limit is not None:
            try:
                sliced = sliced[: max(0, int(limit))]
            except (TypeError, ValueError):
                pass
        return {"code": 0, "message": "ok (local snapshot)", "items": sliced, "total": len(full)}
