"""扫描 ERP 中「可完整跑通补货决策」的 SKU（只读）。

判定口径与补货规则一致：
- 销量：观察日前 N 天窗口（默认 30 天）内有销量；
- 库存：本地仓有量 + FBA 仓有量（缺 FBA 的会单独列出，可用本地演示补充机制补齐）；
- 规则：商品主数据有 cost / procurement_lead_days / moq / default_carton_qty，
  且 /replenishment 有 safety_days；
- 报价：观察日当天有效（valid_from ≤ as_of ≤ valid_to，status 不在 disabled/void/invalid），
  且供应商主数据在用（启用 / 合作中 / 正常）。

用法：
  python scripts/scan_replenishable_skus.py --as-of 2026-03-31
  python scripts/scan_replenishable_skus.py --as-of 2026-03-31 --json-out output/replenishable_skus_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adapters.erp_client import ERPClient  # noqa: E402
from src.agents.replenishment_inputs import is_fba_scope  # noqa: E402
from src.config import load_settings  # noqa: E402

ACTIVE_SUPPLIER_KEYWORDS = ("启用", "合作中", "正常")


def _pages(client: ERPClient, key: str, params: dict) -> list[dict]:
    out: list[dict] = []
    offset = 0
    while True:
        payload = client.get_raw(key, {**params, "limit": 100, "offset": offset})
        items = payload.get("items") or []
        out.extend(items)
        total = payload.get("total") or 0
        offset += 100
        if offset >= total or not items:
            break
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描 ERP 可跑通补货的 SKU")
    parser.add_argument("--as-of", default="2026-03-31")
    parser.add_argument("--window-days", type=int, default=30)
    parser.add_argument("--json-out", default="output/replenishable_skus_report.json")
    args = parser.parse_args(argv)

    as_of = date.fromisoformat(args.as_of)
    window_start = as_of - timedelta(days=args.window_days)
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

    # 1) 销量（窗口内全量扫描，按 SKU 汇总）
    sales: Counter = Counter()
    orders_scanned = 0
    offset = 0
    while True:
        payload = client.get_raw("sales_orders", {
            "limit": 100, "offset": offset,
            "date_from": window_start.isoformat(), "date_to": as_of.isoformat(),
        })
        items = payload.get("items") or []
        orders_scanned += len(items)
        for order in items:
            for line in order.get("item_list") or []:
                sales[line.get("sku")] += int(line.get("quantity") or 0)
        offset += 100
        total = payload.get("total") or 0
        if offset >= total or not items:
            break

    # 2) 库存（本地 / FBA）
    inventory: dict[str, dict[str, float]] = defaultdict(lambda: {"local": 0.0, "fba": 0.0})
    for row in _pages(client, "inventory", {}):
        scope = "fba" if is_fba_scope(row.get("warehouse_name")) else "local"
        qty = row.get("available")
        if qty is None:
            qty = row.get("quantity") or 0
        inventory[row.get("sku")][scope] += float(qty or 0)

    # 3) 商品主数据与补货规则
    products: dict[str, dict] = {}
    for row in _pages(client, "products", {}):
        products[row.get("sku")] = row
    rules: dict[str, dict] = {}
    for row in _pages(client, "replenishment", {}):
        rules.setdefault(row.get("sku"), row)

    # 4) 报价与供应商
    suppliers = {str(s.get("supplier_code")): s for s in _pages(client, "suppliers", {})}
    quotes: dict[str, list[dict]] = defaultdict(list)
    for row in _pages(client, "supplier_quotes", {}):
        if not row.get("enabled"):
            continue
        if str(row.get("status") or "").lower() in {"disabled", "void", "invalid"}:
            continue
        valid_from = row.get("valid_from") or "0000-01-01"
        valid_to = row.get("valid_to") or "9999-12-31"
        if not (str(valid_from) <= args.as_of <= str(valid_to)):
            continue
        quotes[row.get("sku")].append(row)

    candidates: list[dict] = []
    missing_fba: list[dict] = []
    for sku, qty in sales.most_common():
        if qty <= 0:
            continue
        prod = products.get(sku) or {}
        rule = rules.get(sku) or {}
        inv = inventory.get(sku) or {"local": 0.0, "fba": 0.0}
        offers = quotes.get(sku) or []
        compliant = []
        for q in offers:
            sup = suppliers.get(str(q.get("supplier_code") or "")) or {}
            status_text = str(sup.get("status_text") or "")
            if any(k in status_text for k in ACTIVE_SUPPLIER_KEYWORDS):
                compliant.append(q)
        rule_ok = bool(
            prod.get("cost") is not None and prod.get("procurement_lead_days")
            and prod.get("moq") and prod.get("default_carton_qty")
            and rule.get("safety_days") is not None
        )
        item = {
            "sku": sku,
            "sales_qty_window": int(qty),
            "local_stock": inv["local"],
            "fba_stock": inv["fba"],
            "rule_ok": rule_ok,
            "cost": prod.get("cost"),
            "moq": prod.get("moq"),
            "lead_days": prod.get("procurement_lead_days"),
            "carton_qty": prod.get("default_carton_qty"),
            "safety_days": rule.get("safety_days"),
            "offers": len(offers),
            "compliant_offers": len(compliant),
            "best_offer": (
                {
                    "supplier_code": compliant[0].get("supplier_code"),
                    "supplier_name": compliant[0].get("supplier_name"),
                    "unit_price": compliant[0].get("unit_price"),
                    "currency": compliant[0].get("currency"),
                    "lead_days": compliant[0].get("lead_days"),
                    "moq": compliant[0].get("minimum_quantity"),
                    "valid_to": compliant[0].get("valid_to"),
                } if compliant else None
            ),
        }
        if rule_ok and compliant and inv["local"] > 0:
            (candidates if inv["fba"] > 0 else missing_fba).append(item)

    report = {
        "scanned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "as_of": args.as_of,
        "window": [window_start.isoformat(), as_of.isoformat()],
        "orders_scanned": orders_scanned,
        "skus_with_sales": len([k for k, v in sales.items() if v > 0]),
        "complete_count": len(candidates),
        "missing_fba_count": len(missing_fba),
        "complete": candidates[:20],
        "missing_fba": missing_fba[:20],
    }
    out = Path(args.json_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("complete", "missing_fba")}, ensure_ascii=False, indent=2))
    print("complete sample:", json.dumps(candidates[:5], ensure_ascii=False)[:800])
    print("missing-fba sample:", json.dumps(missing_fba[:5], ensure_ascii=False)[:800])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
