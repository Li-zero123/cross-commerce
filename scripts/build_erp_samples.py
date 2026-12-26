"""构建本地 ERP 补货样本：先从真实 ERP 只读拉取，再按清单补充缺失字段（演示用，逐项留痕）。

用法：
    python scripts/build_erp_samples.py --list         # 查看内置样本清单与补充项
    python scripts/build_erp_samples.py                # 构建全部样本到 data/erp_snapshots/
    python scripts/build_erp_samples.py --only TEE-RD-S@2026-03-31

说明：
- 原始数据只来自 ERP 只读 GET（scripts/pull_erp_snapshot.py 同款拉取逻辑）；
- 对 ERP 数据不完整的 SKU，按 SAMPLES 中显式声明的补充项补齐缺失字段（库存/规则/供应商状态/销量），
  写入快照 meta.supplements 并在行内标记 supplement=true，UI 标注「含本地演示补充，非 ERP 实测」；
- 不修改 ERP 数据，不写入任何写接口。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adapters.erp_adapter import ERPAdapter  # noqa: E402
from src.adapters.erp_client import ERPClient  # noqa: E402
from src.adapters.erp_snapshot import (  # noqa: E402
    DEFAULT_SNAPSHOT_DIR,
    pull_replenishment_snapshot,
)
from src.config import load_settings  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402

_FBA_ROW = {
    "warehouse_name": "美国FBA平台仓（演示补充）",
    "batch_no": "DEMO-FBA-SUPPLEMENT",
}

# 样本清单：TEE-RD-S 为 ERP 原生完整样本（无补充）；其余样本声明各自缺失的演示补充项。
SAMPLES: list[dict[str, Any]] = [
    {
        "key": "TEE-RD-S@2026-03-31",
        "sku": "TEE-RD-S",
        "as_of": "2026-03-31",
        "include_shipments": False,
        "supplements": [],
        "note": "ERP 原生完整样本：销量/规则/双仓库存/有效报价均来自 ERP，无人工补充",
    },
    {
        "key": "RA10-20261113-01-TEE-BK-XL@2026-11-29",
        "sku": "RA10-20261113-01-TEE-BK-XL",
        "as_of": "2026-11-29",
        "include_shipments": False,
        "supplements": [
            {
                "op": "add",
                "dataset": "inventory",
                "row": {
                    "sku": "RA10-20261113-01-TEE-BK-XL",
                    **_FBA_ROW,
                    "batch_no": "DEMO-FBA-SUP-RA10",
                    "wid": 9001,
                    "quantity": 30,
                    "available": 28,
                },
                "reason": "ERP 仅返回两个本地教学仓（无 FBA 仓库存行），补 1 条 FBA 示范仓记录以演示双仓口径",
            },
        ],
        "note": "ERP 缺 FBA 库存；其余（销量 49、规则 3/7/5/5、CNY 25 报价）均为 ERP 原始数据",
    },
    {
        "key": "HL-DEMO-BOX-GY@2026-11-29",
        "sku": "HL-DEMO-BOX-GY",
        "as_of": "2026-11-29",
        "include_shipments": False,
        "supplements": [
            {
                "op": "add",
                "dataset": "replenishment",
                "row": {
                    "sku": "HL-DEMO-BOX-GY",
                    "lead_days": 7,
                    "safety_days": 7,
                    "moq": 8,
                    "created_at": "2026-11-18T09:00:00+00:00",
                },
                "reason": "ERP 无 /replenishment 记录（safety_days 缺失），按商品主数据交期/MOQ 补一条安全库存 7 天规则",
            },
            {
                "op": "add",
                "dataset": "inventory",
                "row": {
                    "sku": "HL-DEMO-BOX-GY",
                    **_FBA_ROW,
                    "batch_no": "DEMO-FBA-SUP-HL01",
                    "wid": 9002,
                    "quantity": 40,
                    "available": 36,
                },
                "reason": "ERP 仅有海岚本地仓（7 行），补 1 条 FBA 示范仓记录",
            },
            {
                "op": "update",
                "dataset": "suppliers",
                "match": {"supplier_code": "HL-NAM-01"},
                "set": {"status_text": "启用"},
                "reason": "ERP 供应商主数据 status_text 为空（报价 HL-NAM-01 已 enabled/effective），补为启用以通过合规过滤",
            },
        ],
        "note": "ERP 缺补货规则/FBA 库存/供应商状态；销量 84、USD 4.00 有效报价为 ERP 原始数据",
    },
    {
        "key": "MY-DEMO-R002-BK-M@2026-11-29",
        "sku": "MY-DEMO-R002-BK-M",
        "as_of": "2026-11-29",
        "include_shipments": False,
        "supplements": [
            {
                "op": "update",
                "dataset": "products",
                "match": {"sku": "MY-DEMO-R002-BK-M"},
                "set": {"default_carton_qty": 10},
                "reason": "ERP 主数据 default_carton_qty=0（非法箱规），按商品规格补为 10 件/箱",
            },
            {
                "op": "update",
                "dataset": "replenishment",
                "match": {"sku": "MY-DEMO-R002-BK-M"},
                "set": {"lead_days": 5, "safety_days": 5, "moq": 1},
                "reason": "ERP /replenishment 记录交期/安全天数/MOQ 均为 0，补 5/5/1（交期取自商品主数据）",
            },
            {
                "op": "add",
                "dataset": "inventory",
                "row": {
                    "sku": "MY-DEMO-R002-BK-M",
                    **_FBA_ROW,
                    "batch_no": "DEMO-FBA-SUP-MY02",
                    "wid": 9003,
                    "quantity": 15,
                    "available": 12,
                },
                "reason": "ERP 仅有本地演示仓（available 7），补 1 条 FBA 示范仓记录",
            },
            {
                "op": "add",
                "dataset": "sales_orders",
                "row": {
                    "id": 990001,
                    "order_sn": "DEMO-SO-MY02-001",
                    "sku": "MY-DEMO-R002-BK-M",
                    "order_time": "2026-11-20 10:00:00",
                    "status_text": "已发货",
                    "currency": "CNY",
                    "item_list": [{"sku": "MY-DEMO-R002-BK-M", "quantity": 20, "unit_price": 29.9}],
                },
                "reason": "ERP 该 SKU 窗口内无销量订单（missing_sales），补 1 条演示销量 20 件",
            },
            {
                "op": "add",
                "dataset": "sales_orders",
                "row": {
                    "id": 990002,
                    "order_sn": "DEMO-SO-MY02-002",
                    "sku": "MY-DEMO-R002-BK-M",
                    "order_time": "2026-11-25 14:00:00",
                    "status_text": "已发货",
                    "currency": "CNY",
                    "item_list": [{"sku": "MY-DEMO-R002-BK-M", "quantity": 10, "unit_price": 29.9}],
                },
                "reason": "补第 2 条演示销量 10 件（30 天合计 30 件，日均 1 件/天，便于验证确定性口径）",
            },
        ],
        "note": "ERP 缺销量/箱规/安全库存/FBA 库存；成本 10.00、5 天交期、CNY 10.00 有效报价为 ERP 原始数据",
    },
]


def _summarize(sample: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": sample["key"],
        "sku": sample["sku"],
        "as_of": sample["as_of"],
        "supplements": [f"{s['op']} {s['dataset']}：{s['reason']}" for s in sample.get("supplements", [])],
        "note": sample.get("note", ""),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="构建本地 ERP 补货样本（只读拉取 + 显式演示补充）")
    parser.add_argument("--out-dir", default=str(DEFAULT_SNAPSHOT_DIR), help="快照输出目录（默认 data/erp_snapshots）")
    parser.add_argument("--only", default="", help="仅构建指定样本 key（见 --list）")
    parser.add_argument("--list", action="store_true", help="仅列出内置样本与补充项")
    args = parser.parse_args()

    configure_logging(logging.WARNING)
    if args.list:
        print(json.dumps([_summarize(s) for s in SAMPLES], ensure_ascii=False, indent=2))
        return 0

    selected = [s for s in SAMPLES if not args.only or s["key"] == args.only]
    if not selected:
        print(f"FAILED: 未知样本 {args.only}（可用 --list 查看）")
        return 1

    settings = load_settings()
    if not settings.erp_credentials_ready():
        print("FAILED: 未配置 ERP_APP_ID / ERP_APP_SECRET（请通过环境变量或 .env 提供）")
        return 2

    client = ERPClient(
        base_url=settings.erp_base_url,
        app_id=settings.erp_app_id,
        app_secret=settings.erp_app_secret,
        verify_ssl=settings.erp_verify_ssl,
        timeout_seconds=settings.erp_timeout_seconds,
        max_retries=settings.erp_max_retries,
        backoff_seconds=settings.erp_backoff_seconds,
        token_ttl_margin_seconds=settings.erp_token_ttl_margin_seconds,
    )
    adapter = ERPAdapter(client)
    results: list[dict[str, Any]] = []
    for sample in selected:
        try:
            res = pull_replenishment_snapshot(
                adapter,
                sku=sample["sku"],
                as_of=sample["as_of"],
                snapshot_dir=args.out_dir,
                include_shipments=bool(sample.get("include_shipments", False)),
                supplements=sample.get("supplements") or None,
            )
            meta = res["meta"]
            results.append({
                "key": sample["key"], "path": res["path"],
                "supplemented": meta.get("supplemented", False),
                "supplement_count": len(meta.get("supplements") or []),
                "datasets": meta.get("datasets"),
            })
            print(
                f"[ok] {sample['key']} -> {res['path']} "
                f"(supplemented={meta.get('supplemented', False)}, "
                f"supplements={len(meta.get('supplements') or [])})",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - CLI 输出可读错误
            print(f"[FAIL] {sample['key']}: {type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret,))}")
            results.append({"key": sample["key"], "error": f"{type(exc).__name__}: {exc}"})
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all("error" not in r for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
