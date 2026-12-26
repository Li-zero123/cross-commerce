"""ERP 自家经营视角（自家口径）销量趋势聚合（只读）。

背景（docs/06_选品数据源建议.md §3 P0-2）：Google Trends 当前网络不可达、公开站抓取被风控，
选品的「趋势」维度长期缺数据，导致五维覆盖权重不足。本模块提供 **自家经营口径** 的真实 ERP 数据：

- 输入：已在 ERP 商品主数据中匹配到的 SKU 列表；
- 主路径：`/api/v1/sales-report?kind=profit&granularity=month&sku=<SKU>`
  服务端按月聚合，一次请求拿到该 SKU 全部月度订单数（实测与 `/sales-orders` 的订单总数一致）；
- 备路径：`/api/v1/sales-orders?q=<SKU>&field=sku`（实测可按 SKU 过滤），客户端聚合
  `item_list.quantity` 与 `order_time`；服务端聚合不可用时使用，分页有上限，截断显式记录；
- 输出：月度序列 + 方向 / 增长率 / 峰值月份，判定阈值与 Google Trends 口径一致
  （后半段均值 > 前半段 ×1.1 为上升，< ×0.9 为下降）；
- 同一次扫描还产出各 SKU 的**订单数 / 贡献利润**明细（`per_sku`），供「自家 Top 竞品排名」
  复用，不再为排名额外打一轮 ERP。

口径边界（务必保留）：
- 这是「自家经营口径」：反映本店铺在售同类 SKU 的实际销量走势，**不是**全市场需求趋势，
  也不代表类目竞争格局；报告与页面必须标明来源类型，不与公开站数据混用；
- 样本不足 4 个月只给序列不给方向；ERP 不可用或无销量时返回 None，由上层显式降级，
  不臆造数值、不编造趋势。
"""
from __future__ import annotations

import time
from typing import Any, Mapping, Sequence

DEFAULT_ORDER_PAGE_SIZE = 100
DEFAULT_MAX_PAGES_PER_SKU = 3
#: 候选 SKU 上限（关键词匹配结果里很多 SKU 无真实成交，逐个探测需要设上限）
DEFAULT_MAX_CANDIDATES = 40
#: 实际参与聚合的 SKU 数量上限（每个有成交的 SKU 需要 1~2 次 ERP 请求，须设上限）
DEFAULT_MAX_SKUS = 5
#: 整体耗时预算（秒）：ERP 单 SKU 查询约 2~4 秒，超预算即停止并如实记录已取到的 SKU
DEFAULT_TIME_BUDGET_SECONDS = 25.0
#: 趋势方向判定阈值（与 Google Trends 口径一致）
UP_RATIO = 1.1
DOWN_RATIO = 0.9
#: 至少要有这么多个月度点才判定方向（样本不足时只给序列不给方向）
MIN_MONTHS_FOR_DIRECTION = 4

SOURCE_LABEL = "ERP 自家销量（sales-report 服务端月度聚合，自家经营口径）"
SOURCE_LABEL_FALLBACK = "ERP 自家销量（sales-orders 客户端聚合，自家经营口径）"


def _text(value: Any) -> str:
    return str(value or "").strip()


def _month_key(value: Any) -> str | None:
    """从 'YYYY-MM' 或 'YYYY-MM-DD' 取 'YYYY-MM'；无法解析返回 None。"""
    raw = _text(value)
    if len(raw) >= 7 and raw[4] in "-/":
        candidate = raw[:7].replace("/", "-")
        parts = candidate.split("-")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return candidate
    return None


def _parse_number(value: Any) -> float | None:
    """解析 ERP 返回的金额/数量（形如 '1,140.47'）；无法解析返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = _text(value).replace(",", "").replace("$", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _currency_of(label: Any) -> str | None:
    """从行标签 '2026-09 · USD' 中取出币种。"""
    raw = _text(label)
    if "·" not in raw:
        return None
    tail = raw.split("·", 1)[1].strip().upper()
    return tail or None


class ErpOwnSalesSource:
    """按 SKU 聚合 ERP 自家月度销量趋势（只读）。"""

    SOURCE_LABEL = SOURCE_LABEL

    def __init__(
        self,
        erp: Any,
        *,
        order_page_size: int = DEFAULT_ORDER_PAGE_SIZE,
        max_pages_per_sku: int = DEFAULT_MAX_PAGES_PER_SKU,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_skus: int = DEFAULT_MAX_SKUS,
        time_budget_seconds: float = DEFAULT_TIME_BUDGET_SECONDS,
    ) -> None:
        self.erp = erp
        self.order_page_size = max(1, min(int(order_page_size), 100))
        self.max_pages_per_sku = max(1, int(max_pages_per_sku))
        self.max_candidates = max(1, int(max_candidates))
        self.max_skus = max(1, int(max_skus))
        self.time_budget_seconds = max(0.0, float(time_budget_seconds))
        self.last_error: str | None = None

    # ------------------------------------------------------------ 服务端月度聚合
    def _monthly_report(self, sku: str, *, date_from: str, date_to: str) -> dict[str, Any]:
        """服务端按月聚合该 SKU 的订单数与贡献利润。

        `/sales-report?kind=profit&granularity=month&sku=<SKU>` 返回
        `summary.rows`：["2026-09 · USD", 订单数, "1,140.47"（贡献利润）, 店铺列表]，
        以及 `metrics`：[["净结算（USD）", "23,430.82", "含退款与平台费用"], ...]。
        实测该订单数与 `/sales-orders?q=<SKU>&field=sku` 的订单总数一致。

        一次请求同时给出「销量」与「贡献利润」两个口径，因此趋势聚合与 Top 竞品排名
        复用同一批请求，不重复打 ERP。
        """
        empty: dict[str, Any] = {"orders": {}, "profit": {}, "currency": None, "metrics": []}
        try:
            raw = self.erp.query_raw(
                "sales_report",
                {
                    "kind": "profit", "granularity": "month", "sku": sku,
                    "date_from": date_from, "date_to": date_to,
                },
            )
        except Exception as exc:  # noqa: BLE001 - ERP 不可用时由上层显式降级
            self.last_error = (
                f"ERP sales-report 查询失败（SKU {sku}）：{type(exc).__name__}: {str(exc)[:120]}"
            )
            return empty
        summary = raw.get("summary") if isinstance(raw, Mapping) else None
        rows = summary.get("rows") if isinstance(summary, Mapping) else None
        orders: dict[str, float] = {}
        profit: dict[str, float] = {}
        currency: str | None = None
        for row in rows or []:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            month = _month_key(_text(row[0]).split(" ")[0])
            if month is None:
                continue
            orders_value = _parse_number(row[1])
            if orders_value is None:
                continue
            if orders_value:
                orders[month] = orders.get(month, 0.0) + orders_value
            if len(row) > 2:
                profit_value = _parse_number(row[2])
                if profit_value is not None:
                    profit[month] = profit.get(month, 0.0) + profit_value
            currency = currency or _currency_of(row[0])
        metrics = raw.get("metrics") if isinstance(raw, Mapping) else None
        return {
            "orders": orders,
            "profit": profit,
            "currency": currency,
            "metrics": [list(m) for m in (metrics or []) if isinstance(m, (list, tuple))],
        }

    # ------------------------------------------------------------ 客户端订单聚合
    def _has_orders(self, sku: str, *, date_from: str, date_to: str) -> bool:
        """轻量探测该 SKU 在窗口内是否有成交。

        无成交的 SKU 查询几乎瞬时返回，有成交的 SKU 会慢一些；因此先用 limit=1 探测，
        只对确有成交的 SKU 做完整聚合，避免对大量无销量 SKU 分页扫描。
        """
        try:
            raw = self.erp.query_raw(
                "sales_orders",
                {"q": sku, "field": "sku", "date_from": date_from, "date_to": date_to, "limit": 1},
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = (
                f"ERP sales-orders 查询失败（SKU {sku}）：{type(exc).__name__}: {str(exc)[:120]}"
            )
            return False
        total = raw.get("total")
        return bool(isinstance(total, int) and not isinstance(total, bool) and total > 0)

    def _units_by_month(
        self, sku: str, *, date_from: str, date_to: str
    ) -> tuple[dict[str, float], dict[str, Any]]:
        """按 SKU 拉取订单并聚合月度销量件数；返回（月度件数, 扫描元信息）。"""
        units: dict[str, float] = {}
        scanned = 0
        total: int | None = None
        pages = 0
        offset = 0
        exhausted = False
        while pages < self.max_pages_per_sku:
            try:
                raw = self.erp.query_raw(
                    "sales_orders",
                    {
                        "q": sku, "field": "sku",
                        "date_from": date_from, "date_to": date_to,
                        "limit": self.order_page_size, "offset": offset,
                    },
                )
            except Exception as exc:  # noqa: BLE001 - ERP 不可用时由上层显式降级
                self.last_error = (
                    f"ERP sales-orders 查询失败（SKU {sku}）：{type(exc).__name__}: {str(exc)[:120]}"
                )
                break
            items = raw.get("items") if isinstance(raw, Mapping) else None
            rows = [dict(x) for x in (items or []) if isinstance(x, Mapping)]
            total_raw = raw.get("total")
            if isinstance(total_raw, int) and not isinstance(total_raw, bool):
                total = total_raw
            if not rows:
                exhausted = True
                break
            pages += 1
            scanned += len(rows)
            for row in rows:
                month = _month_key(row.get("order_time"))
                if month is None:
                    continue
                qty = 0.0
                for item in row.get("item_list") or []:
                    if not isinstance(item, Mapping):
                        continue
                    if _text(item.get("sku")).upper() != sku.upper():
                        continue
                    try:
                        qty += float(item.get("quantity") or 0)
                    except (TypeError, ValueError):
                        continue
                if qty:
                    units[month] = units.get(month, 0.0) + qty
            offset += len(rows)
            if total is not None and offset >= total:
                exhausted = True
                break
            if len(rows) < self.order_page_size:
                exhausted = True
                break
        truncated = bool(not exhausted and total is not None and scanned < total)
        return units, {"scanned": scanned, "total": total, "pages": pages, "truncated": truncated}

    # ------------------------------------------------------------ 对外接口
    def fetch_own_store_metrics(
        self, skus: Sequence[str], *, date_from: str, date_to: str
    ) -> dict[str, Any] | None:
        """一次 ERP 扫描同时得到「自家月度销量趋势」与「各 SKU 销量 / 贡献利润」明细。

        候选 SKU 通常来自关键词匹配，其中相当一部分在 ERP 中没有真实成交；
        因此按候选顺序逐个聚合，凑满 `max_skus` 个有销量的 SKU 即停止，
        避免对全部候选做无意义的分页扫描（候选上限 `max_candidates` 控制请求量）。

        返回的 `per_sku` 同时供趋势聚合与 Top 竞品排名使用，避免为排名再打一轮 ERP。
        """
        self.last_error = None
        candidates: list[str] = []
        seen: set[str] = set()
        for sku in skus:
            text = _text(sku)
            if text and text.upper() not in seen:
                seen.add(text.upper())
                candidates.append(text)
        if not candidates:
            self.last_error = "未匹配到可用于销量聚合的 ERP SKU"
            return None
        merged: dict[str, float] = {}
        per_sku: list[dict[str, Any]] = []
        truncated_any = False
        used: list[str] = []
        source = SOURCE_LABEL
        started = time.monotonic()
        budget_exhausted = False
        for sku in candidates[: self.max_candidates]:
            if self.time_budget_seconds and (time.monotonic() - started) > self.time_budget_seconds:
                budget_exhausted = True
                break
            # 先用 limit=1 轻量探测有无成交：空 SKU 几乎瞬时返回，可低成本剔除
            if not self._has_orders(sku, date_from=date_from, date_to=date_to):
                per_sku.append({"sku": sku, "orders": 0, "profit": 0.0, "months": 0, "skipped": True})
                continue
            report = self._monthly_report(sku, date_from=date_from, date_to=date_to)
            if report["orders"]:
                per_sku.append({
                    "sku": sku,
                    "metric": "orders",
                    "orders": sum(report["orders"].values()),
                    "profit": sum(report["profit"].values()),
                    "months": len(report["orders"]),
                    "currency": report.get("currency"),
                })
                used.append(sku)
                for month, orders in report["orders"].items():
                    merged[month] = merged.get(month, 0.0) + orders
                if len(used) >= self.max_skus:
                    break
                continue
            # 服务端聚合不可用时回退客户端订单聚合（只给件数口径，无利润）
            units, meta = self._units_by_month(sku, date_from=date_from, date_to=date_to)
            truncated_any = truncated_any or bool(meta.get("truncated"))
            per_sku.append({
                "sku": sku,
                "metric": "units",
                "orders": sum(units.values()),
                "profit": None,
                "months": len(units),
                "currency": None,
                **meta,
            })
            if units:
                used.append(sku)
                source = SOURCE_LABEL_FALLBACK
                for month, qty in units.items():
                    merged[month] = merged.get(month, 0.0) + qty
                if len(used) >= self.max_skus:
                    break
        if not merged:
            self.last_error = (
                f"ERP 自家销量聚合为空（候选 SKU {len(candidates)} 个在窗口 {date_from}~{date_to} 均无成交）"
                + ("；已达耗时预算" if budget_exhausted else "")
            )
            return None
        direction, growth, formula, peak_months, evidence = trend_from_monthly(merged)
        trend = {
            "series": [{"date": month, "value": round(merged[month], 1)} for month in sorted(merged)],
            "months": len(merged),
            "direction": direction,
            "growth": growth,
            "peak_months": peak_months,
            "formula": formula,
            "evidence": evidence,
        }
        return {
            **trend,
            "trend": trend,
            "source": source,
            "caliber": "own_store",
            "per_sku": per_sku,
            "skus_with_sales": used,
            "skus_queried": candidates[: self.max_candidates],
            "truncated": truncated_any,
            "budget_exhausted": budget_exhausted,
            "elapsed_seconds": round(time.monotonic() - started, 1),
            "window": [date_from, date_to],
        }

    def fetch_own_store_trend(
        self, skus: Sequence[str], *, date_from: str, date_to: str
    ) -> dict[str, Any] | None:
        """聚合候选 SKU 的自家月度销量趋势（兼容入口；数据取自 `fetch_own_store_metrics`）。"""
        payload = self.fetch_own_store_metrics(skus, date_from=date_from, date_to=date_to)
        if payload is None:
            return None
        return payload


def trend_from_monthly(
    monthly: Mapping[str, float],
) -> tuple[str | None, float | None, str, list[dict[str, Any]], dict[str, Any]]:
    """按「前后半段均值 ±10%」判定方向（与 Google Trends 口径一致）。

    返回 (direction, growth, formula, peak_months, evidence)；月度样本不足时 direction 为 None。
    """
    items = sorted(monthly.items())
    if not items:
        return None, None, "无月度样本", [], {}
    values = [float(v) for _, v in items]
    peak_months = [
        {
            "rank": i + 1, "month": month, "year": month[:4], "label": month,
            "value": round(float(value), 1),
        }
        for i, (month, value) in enumerate(sorted(items, key=lambda kv: kv[1], reverse=True)[:3])
    ]
    if len(items) < MIN_MONTHS_FOR_DIRECTION:
        return (
            None, None,
            f"月度样本 {len(items)} 个，不足 {MIN_MONTHS_FOR_DIRECTION} 个，不判定趋势方向",
            peak_months,
            {"months": [m for m, _ in items]},
        )
    half = len(items) // 2
    earlier, recent = values[:half], values[half:]
    avg_earlier = sum(earlier) / len(earlier)
    avg_recent = sum(recent) / len(recent)
    direction = "stable"
    if avg_earlier > 0 and avg_recent > avg_earlier * UP_RATIO:
        direction = "up"
    elif avg_earlier > 0 and avg_recent < avg_earlier * DOWN_RATIO:
        direction = "down"
    growth = None
    formula = "N/A（前段均值为 0）"
    if avg_earlier > 0:
        growth = round((avg_recent - avg_earlier) / avg_earlier * 100, 1)
        formula = f"({avg_recent:.1f} - {avg_earlier:.1f}) / {avg_earlier:.1f} × 100 = {growth}%"
    evidence = {
        "earlier_period": {m: round(float(v), 1) for m, v in items[:half]},
        "recent_period": {m: round(float(v), 1) for m, v in items[half:]},
        "earlier_avg": round(avg_earlier, 2),
        "recent_avg": round(avg_recent, 2),
        "threshold": f"上升 > ×{UP_RATIO}；下降 < ×{DOWN_RATIO}",
    }
    return direction, growth, formula, peak_months, evidence


__all__ = ["ErpOwnSalesSource", "trend_from_monthly"]
