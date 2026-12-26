"""批量拉取「可跑通补货」的 ERP 快照（只读）。

用法：
  # 先扫描候选 SKU
  python scripts/scan_replenishable_skus.py --as-of 2026-03-31
  # 再批量拉取快照（读取扫描报告）
  python scripts/pull_replenishable_snapshots.py --as-of 2026-03-31
  python scripts/pull_replenishable_snapshots.py --as-of 2026-03-31 --sku TEE-RD-S --sku SKT-BK-XL
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adapters.erp_client import ERPClient  # noqa: E402
from src.adapters.erp_snapshot import pull_replenishment_snapshot  # noqa: E402
from src.config import load_settings  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量拉取可跑通补货的 ERP 快照")
    parser.add_argument("--as-of", default="2026-03-31")
    parser.add_argument("--sku", action="append", default=[], help="指定 SKU（可重复）；不给则读取扫描报告")
    parser.add_argument("--report", default="output/replenishable_skus_report.json")
    parser.add_argument("--snapshot-dir", default=None)
    parser.add_argument("--json-out", default="output/pull_replenishable_snapshots_report.json")
    args = parser.parse_args(argv)

    skus = list(args.sku)
    if not skus:
        report_path = Path(args.report)
        if not report_path.exists():
            print(f"未找到扫描报告 {report_path}，请先运行 scripts/scan_replenishable_skus.py", file=sys.stderr)
            return 2
        report = json.loads(report_path.read_text(encoding="utf-8"))
        skus = [row["sku"] for row in report.get("complete", [])]

    settings = load_settings()
    if not settings.erp_credentials_ready():
        print("ERP 凭据未配置", file=sys.stderr)
        return 2
    client = ERPClient(
        base_url=settings.erp_base_url,
        app_id=settings.erp_app_id,
        app_secret=settings.erp_app_secret,
        verify_ssl=settings.erp_verify_ssl,
        timeout_seconds=settings.erp_timeout_seconds,
        max_retries=settings.erp_max_retries,
        backoff_seconds=settings.erp_backoff_seconds,
    )
    adapter = _adapter(client)

    results: list[dict] = []
    for sku in skus:
        try:
            res = pull_replenishment_snapshot(
                adapter, sku=sku, as_of=date.fromisoformat(args.as_of),
                snapshot_dir=args.snapshot_dir,
            )
            results.append({
                "sku": sku, "ok": True, "path": res["path"],
                "datasets": res["meta"]["datasets"],
                "sales_orders_kept": res["meta"]["sales_orders_kept"],
            })
            print(f"[OK] {sku} -> {res['path']}")
        except Exception as exc:  # noqa: BLE001 - 批量拉取如实记录失败
            results.append({"sku": sku, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[FAIL] {sku}: {type(exc).__name__}: {exc}")

    out = Path(args.json_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"as_of": args.as_of, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for r in results if r.get("ok"))
    print(f"完成：{ok}/{len(results)} 个快照")
    return 0 if ok == len(results) else 1


def _adapter(client: ERPClient):
    from src.adapters.erp_adapter import ERPAdapter

    return ERPAdapter(client)


if __name__ == "__main__":
    raise SystemExit(main())
