"""真实只读冒烟：认证 + 27 个只读 GET 接口 = 28/28。

用法（凭据仅通过环境变量，不写入代码/日志）：
    set ERP_APP_ID / ERP_APP_SECRET / ERP_VERIFY_SSL=false
    python scripts/smoke_erp.py [--json-out output/smoke_erp_report.json]

只调用：POST access-token（认证）与 27 个 GET 只读接口；不调用任何采购写接口。
退出码：0 = 28/28 通过；1 = 存在失败；2 = 凭据未配置。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adapters.erp_adapter import ERPAdapter  # noqa: E402
from src.adapters.erp_client import ERPClient  # noqa: E402
from src.adapters.erp_contracts import get_contract  # noqa: E402
from src.config import load_settings  # noqa: E402
from src.domain.errors import DomainError, ERPError  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402


def _print_rows(rows: list[dict[str, Any]]) -> None:
    header = f"{'#':>2} {'结果':<4} {'HTTP':>4} {'ms':>5}  {'接口':<26} {'路径':<36} {'参数':<14} {'total':>9}"
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['index']:>2} {'通过' if row['ok'] else '失败':<4} "
            f"{str(row['status']) if row['status'] is not None else '-':>4} "
            f"{str(row['elapsed_ms']) if row['elapsed_ms'] is not None else '-':>5}  "
            f"{row['name'][:24]:<26} {row['path'][:34]:<36} "
            f"{str(row['params'])[:12]:<14} {str(row['total']) if row['total'] is not None else '-':>9}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="ERP 28 接口只读冒烟")
    parser.add_argument("--json-out", default="", help="可选：写入 JSON 报告的路径")
    args = parser.parse_args()

    configure_logging(logging.WARNING)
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
    secrets = (settings.erp_app_secret, settings.llm_api_key)

    rows: list[dict[str, Any]] = []
    auth_contract = get_contract("access_token")
    started = time.perf_counter()
    try:
        client.authenticate()
        rows.append(
            {
                "index": auth_contract.index,
                "key": auth_contract.key,
                "name": auth_contract.name,
                "method": auth_contract.method,
                "path": auth_contract.path,
                "params": {"appId": "<redacted>", "appSecret": "<redacted>"},
                "ok": True,
                "status": 200,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "total": None,
                "items": None,
                "error": None,
            }
        )
    except (ERPError, DomainError) as exc:
        rows.append(
            {
                "index": auth_contract.index,
                "key": auth_contract.key,
                "name": auth_contract.name,
                "method": auth_contract.method,
                "path": auth_contract.path,
                "params": {"appId": "<redacted>", "appSecret": "<redacted>"},
                "ok": False,
                "status": getattr(exc, "status", None),
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "total": None,
                "items": None,
                "error": scrub(f"{type(exc).__name__}: {exc}", secrets=secrets),
            }
        )
        _print_rows(rows)
        print("\nRESULT: 认证失败，终止冒烟（不继续调用只读接口）。")
        return 1

    rows.extend(adapter.probe_all())
    rows.sort(key=lambda r: r["index"])

    for row in rows:
        if row.get("error"):
            row["error"] = scrub(row["error"], secrets=secrets)

    _print_rows(rows)
    failed = [r for r in rows if not r["ok"]]
    passed = len(rows) - len(failed)
    print(f"\nRESULT: {passed}/{len(rows)} PASSED")
    for row in failed:
        print(f"  FAILED #{row['index']} {row['key']} {row['path']}: {row['error']}")

    if args.json_out:
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "base_url": settings.erp_base_url,
            "mode": "readonly",
            "write_side_enabled": False,
            "passed": passed,
            "total": len(rows),
            "rows": rows,
        }
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"REPORT: {out_path}")

    return 0 if not failed and len(rows) == 26 else 1


if __name__ == "__main__":
    raise SystemExit(main())
