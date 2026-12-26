"""选品 Agent 的 ERP 只读数据适配：customer-voice（真实评论）与 supplier-quotes（已登记报价）。

数据源（docs/ERP-OpenAPI.yaml v5.1.0；只读 GET）：
- `/api/v1/products?q=<keyword>`：将品类关键词匹配到 ERP 商品主数据（SKU）；
- `/api/v1/customer-voice?kind=reviews`：商品评论（无 sku/keyword 服务端过滤，按匹配到的 SKU 客户端过滤，
  分页扫描并有页数上限，截断时显式记录）；
- `/api/v1/supplier-quotes?sku=<SKU>`：供应商报价（含交期、有效期、起订量、起订金额、版本与状态）。

边界：
- 匹配不到商品时不发起评论扫描，返回 None 并写明原因，由 Agent 回退到原公开评论抓取/摘要口径；
- 不写任何数据；不编造缺失字段；
- 评论映射保留 ERP 原始字段（review_id / sku / platform / store_name 等）供证据追溯。
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from src.adapters.erp_own_sales import ErpOwnSalesSource

DEFAULT_REVIEW_PAGE_SIZE = 100
DEFAULT_REVIEW_MAX_PAGES = 20
DEFAULT_QUOTE_PAGE_SIZE = 100
DEFAULT_MAX_SKUS_FOR_QUOTES = 5
DEFAULT_MAX_SKUS_FOR_SALES = 5


def _text(value: Any) -> str:
    return str(value or "").strip()


class ErpSelectionData:
    """ERP 选品数据源适配器（实现 Agent 的 ERP 数据端口）。"""

    def __init__(
        self,
        erp: Any,
        *,
        review_page_size: int = DEFAULT_REVIEW_PAGE_SIZE,
        review_max_pages: int = DEFAULT_REVIEW_MAX_PAGES,
        quote_page_size: int = DEFAULT_QUOTE_PAGE_SIZE,
        max_skus_for_quotes: int = DEFAULT_MAX_SKUS_FOR_QUOTES,
        max_skus_for_sales: int = DEFAULT_MAX_SKUS_FOR_SALES,
    ) -> None:
        self.erp = erp
        self.review_page_size = max(1, min(int(review_page_size), 100))
        self.review_max_pages = max(1, int(review_max_pages))
        self.quote_page_size = max(1, min(int(quote_page_size), 100))
        self.max_skus_for_quotes = max(1, int(max_skus_for_quotes))
        self.max_skus_for_sales = max(1, int(max_skus_for_sales))
        self.last_error: str | None = None
        self.last_review_meta: dict[str, Any] = {}
        self.last_quote_meta: dict[str, Any] = {}
        self._own_sales = ErpOwnSalesSource(erp)

    # ------------------------------------------------------------ 商品匹配
    def _find_products(self, keyword: str, *, limit: int = 50) -> list[dict[str, Any]]:
        try:
            raw = self.erp.query_raw("products", {"q": keyword, "limit": limit})
        except Exception as exc:  # noqa: BLE001 - ERP 不可用由 Agent 显式降级
            self.last_error = f"ERP products 查询失败：{type(exc).__name__}: {str(exc)[:120]}"
            return []
        items = raw.get("items") if isinstance(raw, Mapping) else None
        rows = [dict(x) for x in (items or []) if isinstance(x, Mapping)]
        if not rows:
            self.last_error = f"ERP 商品主数据未匹配到关键词「{keyword}」"
        return rows

    @staticmethod
    def _skus_of(products: Sequence[Mapping[str, Any]]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for product in products:
            sku = _text(product.get("sku"))
            if sku and sku.upper() not in seen:
                seen.add(sku.upper())
                out.append(sku)
        return out

    # ------------------------------------------------------------ 真实评论
    def fetch_reviews(
        self, keyword: str, marketplace: str = "US", max_reviews: int = 5
    ) -> dict[str, Any] | None:
        """按关键词匹配 ERP 商品后读取 customer-voice 评论；无匹配返回 None 并记录 last_error。"""
        self.last_error = None
        self.last_review_meta = {}
        kw = _text(keyword)
        if not kw:
            self.last_error = "关键词为空"
            return None
        if max_reviews <= 0:
            self.last_error = "未启用逐条评论（max_reviews=0）"
            return None
        products = self._find_products(kw)
        if not products:
            return None
        matched_skus = self._skus_of(products)
        if not matched_skus:
            self.last_error = f"ERP 商品主数据匹配到 {len(products)} 条，但无可用 SKU"
            return None
        sku_set = {s.upper() for s in matched_skus}
        collected: list[dict[str, Any]] = []
        scanned = 0
        offset = 0
        total: int | None = None
        pages = 0
        exhausted = False
        while len(collected) < max_reviews and pages < self.review_max_pages:
            try:
                raw = self.erp.query_raw(
                    "customer_voice",
                    {"kind": "reviews", "limit": self.review_page_size, "offset": offset},
                )
            except Exception as exc:  # noqa: BLE001
                self.last_error = (
                    f"ERP customer-voice 查询失败（已扫描 {scanned} 条）：{type(exc).__name__}: {str(exc)[:120]}"
                )
                if not collected:
                    return None
                break
            items = [dict(x) for x in (raw.get("items") or []) if isinstance(x, Mapping)]
            total_raw = raw.get("total")
            if isinstance(total_raw, int) and not isinstance(total_raw, bool):
                total = total_raw
            if not items:
                exhausted = True
                break
            pages += 1
            scanned += len(items)
            for item in items:
                sku = _text(item.get("sku"))
                related = _text(item.get("related_no"))
                if sku.upper() not in sku_set and related.upper() not in sku_set:
                    continue
                rating = item.get("rating")
                title = _text(item.get("title"))
                body = _text(item.get("body"))
                if rating is None and not title and not body:
                    continue
                collected.append({
                    "asin": related or sku or f"ERP-{item.get('id')}",
                    "rating": str(rating) if rating is not None else None,
                    "title": title,
                    "text": body,
                    "date": item.get("business_date") or item.get("created_at"),
                    "verified": None,
                    "helpful": None,
                    "sku": sku or None,
                    "platform": _text(item.get("platform")) or None,
                    "store_name": _text(item.get("store_name")) or None,
                    "review_id": item.get("id"),
                    "visibility": _text(item.get("visibility")) or None,
                })
                if len(collected) >= max_reviews:
                    break
            offset += len(items)
            if len(items) < self.review_page_size:
                exhausted = True
                break
            if total is not None and offset >= total:
                exhausted = True
                break
        truncated = bool(
            not exhausted
            and len(collected) < max_reviews
            and total is not None
            and offset < total
        )
        meta = {
            "matched_skus": matched_skus[:10],
            "matched_product_count": len(matched_skus),
            "scanned": scanned,
            "total": total,
            "pages": pages,
            "truncated": truncated,
        }
        self.last_review_meta = meta
        if not collected:
            self.last_error = (
                f"ERP customer-voice 已扫描 {scanned}/{total if total is not None else '?'} 条，"
                f"未匹配到商品 SKU（{'、'.join(matched_skus[:5])}）"
                + ("；已达页数上限截断" if truncated else "")
            )
            return None
        return {"reviews": collected[:max_reviews], **meta}

    # ------------------------------------------------------------ 自家销量趋势
    def fetch_own_store_trend(
        self, keyword: str, *, date_from: str, date_to: str
    ) -> dict[str, Any] | None:
        """按关键词匹配 ERP 商品后聚合自家销量趋势（自家经营口径）。

        与 `fetch_reviews` / `fetch_supplier_quotes` 一样先做商品匹配；匹配到的 SKU 按
        销量上限截取，再由 `ErpOwnSalesSource` 聚合月度销量。无匹配 / 无销量时返回 None，
        原因写入 `last_error`，由上层显式降级（不冒充全市场需求趋势）。
        """
        self.last_error = None
        kw = _text(keyword)
        if not kw:
            self.last_error = "关键词为空"
            return None
        products = self._find_products(kw)
        if not products:
            return None
        skus = self._skus_of(products)
        if not skus:
            self.last_error = f"ERP 商品主数据匹配到 {len(products)} 条，但无可用 SKU"
            return None
        selected = skus[: self.max_skus_for_sales]
        payload = self._own_sales.fetch_own_store_trend(
            skus, date_from=date_from, date_to=date_to
        )
        if payload is None:
            self.last_error = self._own_sales.last_error or "ERP 自家销量聚合为空"
            return None
        payload["matched_skus"] = skus
        payload["skus_queried"] = payload.get("skus_with_sales") or selected
        payload["skus_truncated"] = len(skus) > len(selected)
        return payload

    # ------------------------------------------------------------ 供应商报价
    def fetch_supplier_quotes(
        self, keyword: str, max_quotes: int = 20
    ) -> list[dict[str, Any]] | None:
        """按关键词匹配 ERP 商品 SKU 后读取已登记供应商报价（最新版本，保留交期/有效期/状态）。"""
        self.last_error = None
        self.last_quote_meta = {}
        kw = _text(keyword)
        if not kw:
            self.last_error = "关键词为空"
            return None
        products = self._find_products(kw)
        if not products:
            return None
        skus = self._skus_of(products)
        if not skus:
            self.last_error = f"ERP 商品主数据匹配到 {len(products)} 条，但无可用 SKU"
            return None
        selected_skus = skus[: self.max_skus_for_quotes]
        collected: dict[str, dict[str, Any]] = {}
        for sku in selected_skus:
            try:
                raw = self.erp.query_raw(
                    "supplier_quotes",
                    {"sku": sku, "limit": self.quote_page_size},
                )
            except Exception as exc:  # noqa: BLE001
                self.last_error = (
                    f"ERP supplier-quotes 查询失败（SKU {sku}）：{type(exc).__name__}: {str(exc)[:120]}"
                )
                continue
            for item in raw.get("items") or []:
                if not isinstance(item, Mapping):
                    continue
                quote_no = _text(item.get("quote_no")) or f"ID-{item.get('id')}"
                existing = collected.get(quote_no)
                version = item.get("version")
                if existing is not None:
                    try:
                        if version is not None and int(version) <= int(existing.get("version") or 0):
                            continue
                    except (TypeError, ValueError):
                        continue
                collected[quote_no] = {
                    "quote_no": quote_no,
                    "quote_id": item.get("id"),
                    "supplier_id": item.get("supplier_id"),
                    "supplier_code": _text(item.get("supplier_code")) or None,
                    "supplier_name": _text(item.get("supplier_name")) or None,
                    "sku": _text(item.get("sku")) or None,
                    "product_name": _text(item.get("product_name")) or None,
                    "currency": (_text(item.get("currency")).upper() or None),
                    "unit_price": item.get("unit_price"),
                    "minimum_quantity": item.get("minimum_quantity"),
                    "minimum_amount": item.get("minimum_amount"),
                    "lead_days": item.get("lead_days"),
                    "valid_from": item.get("valid_from"),
                    "valid_to": item.get("valid_to"),
                    "enabled": item.get("enabled"),
                    "version": item.get("version"),
                    "status": _text(item.get("status")) or None,
                    "source": "ERP supplier-quotes",
                }
        rows = list(collected.values())
        meta = {
            "skus_queried": selected_skus,
            "skus_total": len(skus),
            "skus_truncated": len(skus) > len(selected_skus),
            "total_quotes": len(rows),
        }
        self.last_quote_meta = meta
        if not rows:
            self.last_error = (
                f"ERP supplier-quotes 未查到 SKU（{'、'.join(selected_skus)}）的报价"
                + (self.last_error or "")
            )
            return None
        # 按 启用优先、状态有效优先、CNY 优先、同币种单价升序 排列（不同币种不比较金额大小）
        status_rank = {"effective": 0, "future": 1, "expired": 2, "disabled": 3}

        def _price_key(row: Mapping[str, Any]) -> tuple[int, int, int, str, float, str]:
            try:
                price = float(str(row.get("unit_price")))
            except (TypeError, ValueError):
                price = float("inf")
            enabled = 0 if row.get("enabled", True) else 1
            status = status_rank.get(str(row.get("status") or "").lower(), 4)
            currency = str(row.get("currency") or "ZZZ")
            return (enabled, status, 0 if currency == "CNY" else 1, currency, price, str(row.get("quote_no") or ""))

        rows.sort(key=_price_key)
        self.last_quote_meta["truncated"] = len(rows) > max_quotes
        return rows[:max_quotes]


__all__ = ["ErpSelectionData"]
