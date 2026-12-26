"""从 ERP 只读拉取补货/库存所需数据，保存为本地快照（离线可复跑）。

用法：
    python scripts/pull_erp_snapshot.py --sku TEE-RD-S --as-of 2026-03-31
    python scripts/pull_erp_snapshot.py --sku TEE-RD-S --as-of 2026-03-31 --include-shipments
    python scripts/pull_erp_snapshot.py --list

只调用 ERP 只读 GET；凭据仅来自环境变量 / .env；快照写入 data/erp_snapshots/。
退出码：0 成功；1 参数/拉取失败；2 未配置凭据。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adapters.erp_adapter import ERPAdapter  # noqa: E402
from src.adapters.erp_client import ERPClient  # noqa: E402
from src.adapters.erp_snapshot import (  # noqa: E402
    DEFAULT_SNAPSHOT_DIR,
    list_snapshots,
    pull_replenishment_snapshot,
)
from src.config import load_settings  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="从 ERP 只读拉取补货所需数据到本地快照")
    parser.add_argument("--sku", default="", help="SKU（如 TEE-RD-S）")
    parser.add_argument("--as-of", default="", help="观察日 YYYY-MM-DD（如 2026-03-31）")
    parser.add_argument("--out-dir", default=str(DEFAULT_SNAPSHOT_DIR), help="快照目录（默认 data/erp_snapshots）")
    parser.add_argument("--sales-days", type=int, default=30, help="销量窗口天数（默认 30）")
    parser.add_argument("--include-shipments", action="store_true", help="同时拉取 /shipments（默认不拉，补货默认不抵扣）")
    parser.add_argument("--list", action="store_true", help="仅列出已有本地快照")
    args = parser.parse_args()

    configure_logging(logging.WARNING)
    if args.list:
        rows = list_snapshots(args.out_dir)
        print(json.dumps([
            {"sku": s["sku"], "as_of": s["as_of"], "pulled_at": s["meta"].get("pulled_at"),
             "path": str(s["path"]), "datasets": s["meta"].get("datasets")}
            for s in rows
        ], ensure_ascii=False, indent=2))
        return 0

    if not args.sku or not args.as_of:
        print("FAILED: 需要 --sku 与 --as-of（或使用 --list 查看已有快照）")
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
    try:
        result = pull_replenishment_snapshot(
            adapter,
            sku=args.sku,
            as_of=args.as_of,
            snapshot_dir=args.out_dir,
            sales_days=args.sales_days,
            include_shipments=args.include_shipments,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 输出可读错误
        print(f"FAILED: {type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret,))}")
        return 1
    print(json.dumps({"path": result["path"], "meta": result["meta"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
