"""真实 ERP 采购写回联调（只创建联调单据，并在验证后作废清理）。

用法：
  python scripts/erp_write_smoke.py                 # 默认联调单据
  python scripts/erp_write_smoke.py --keep          # 不作废，保留单据（需人工清理）
  python scripts/erp_write_smoke.py --json-out output/erp_write_smoke_report.json

流程：
  1) 认证 + 查询供应商主数据（只读）；
  2) 写前幂等查询（custom_order_sn / order_sn）；
  3) POST /api/v1/purchase-orders 创建联调采购单；
  4) 回读校验单据字段；
  5) 幂等验证：同键再写一次应复用既有单据（不重复创建）；
  6) POST /api/v1/workflows/purchase-orders/{id}/void 作废清理（除非 --keep）。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adapters.erp_client import ERPClient  # noqa: E402
from src.adapters.purchase_order_writer import (  # noqa: E402
    ErpPurchaseOrderWriter,
    void_purchase_order,
)
from src.config import load_settings  # noqa: E402
from src.domain.models import PurchaseOrder  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实 ERP 采购写回联调")
    parser.add_argument("--sku", default="TEE-RD-S")
    parser.add_argument("--supplier-name", default="杭州青缇针织有限公司")
    parser.add_argument("--quantity", type=int, default=1)
    parser.add_argument("--unit-price", type=float, default=39.0)
    parser.add_argument("--keep", action="store_true", help="联调后不作废（保留单据）")
    parser.add_argument("--json-out", default="output/erp_write_smoke_report.json")
    args = parser.parse_args(argv)

    settings = load_settings()
    if not settings.erp_credentials_ready():
        print("ERP 凭据未配置，无法联调", file=sys.stderr)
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
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    order_sn = f"PO-LINK-{stamp}"
    idempotency_key = f"LINK-{stamp}"

    order = PurchaseOrder(
        idempotency_key=idempotency_key,
        sku=args.sku,
        supplier_code="LINK",
        supplier_name=args.supplier_name,
        quantity=args.quantity,
        unit_price=__import__("decimal").Decimal(str(args.unit_price)),
        cargo_value=__import__("decimal").Decimal(str(args.unit_price)) * args.quantity,
        currency="CNY",
        as_of=date.today(),
        target_arrival_date=date.today(),
    )

    writer = ErpPurchaseOrderWriter(client, purchase_user="link-test")
    report: dict[str, object] = {
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "order_sn": order_sn,
        "idempotency_key": idempotency_key,
        "steps": [],
    }

    try:
        suppliers = client.get_raw("suppliers", {"limit": 1})
        report["steps"].append({"step": "suppliers_probe", "ok": True, "total": suppliers.get("total")})

        receipt = writer.write(order, po_no=order_sn)
        report["steps"].append({"step": "create", "ok": True, "receipt": receipt})
        external_id = receipt.get("external_id")

        reread = writer.find_existing(idempotency_key=idempotency_key, po_no=order_sn) or {}
        report["steps"].append({
            "step": "readback", "ok": bool(reread),
            "order_sn": reread.get("order_sn"),
            "status_text": reread.get("status_text"),
            "amount": reread.get("amount"),
            "item_list": reread.get("item_list"),
        })

        again = writer.write(order, po_no=order_sn)
        report["steps"].append({
            "step": "idempotent_retry", "ok": bool(again.get("idempotent_hit")),
            "po_no": again.get("po_no"), "idempotent_hit": again.get("idempotent_hit"),
        })

        if not args.keep and external_id is not None:
            void_result = void_purchase_order(client, external_id)
            report["steps"].append({
                "step": "void", "ok": True,
                "code": void_result.get("code"),
                "status_text": (void_result.get("data") or {}).get("status_text"),
            })
        elif args.keep:
            report["steps"].append({"step": "void", "ok": True, "skipped": True, "reason": "--keep"})
        report["ok"] = True
    except Exception as exc:  # noqa: BLE001 - 联调脚本如实记录失败
        report["ok"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
    report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    out = Path(args.json_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
