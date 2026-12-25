"""1688 频道页供应商寻源只读爬虫（选品调研 FR-011）。

数据来源：1688 中文 SEO 频道页 `https://www.1688.com/chanpin/-<关键词GBK Hex>.html`（公开页面，无需登录）。
解析字段：商品标题、报价（CNY）、起订量（起订/起批）、供应商名称、已售、回头率、商品链接。
不绕过登录/验证码：页面无商品卡片时返回空并记录原因。
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup

from src.adapters.amazon_crawler import DemoBaseCrawler

_OFFER_RE = re.compile(r"https?://detail\.1688\.com/offer/(\d+)\.html")
_PRICE_RE = re.compile(r"[¥￥]\s*([\d\s,.]+)")
_MOQ_RE = re.compile(
    r"(\d+)\s*(包|件|个|盒|袋|套|箱|只|条|瓶|支|斤|千克|kg|对|双|张|卷|台|辆|把|份|罐|桶|片|粒|枚|本|副|组|米|cm|mm|m)?\s*(?:起订|起批)"
)
_SALES_RE = re.compile(r"已售\s*([\d.,]+\+?\s*[kKwW万]?\s*[件笔]?)")
_REPURCHASE_RE = re.compile(r"回头率[:：]\s*(\d+(?:\.\d+)?)%")
_COMPANY_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9（）()·]{2,30}?(?:有限责任公司|股份有限公司|有限公司|商行|经营部|工厂|工作室))"
)
# 搜索主商品时排除明显配件，避免低价滤芯/水泵挤占供应商候选
_ACCESSORY_TERMS = ("滤芯", "滤网", "滤棉", "过滤棉", "滤材", "活性炭", "替换装", "配件", "耗材", "增压泵")


def _is_accessory_title(title: str) -> bool:
    """主商品搜索时排除纯配件/耗材标题（保留「with filter(s)」的整机商品）。"""
    if any(term in title for term in _ACCESSORY_TERMS):
        return True
    lower = title.lower()
    if "filter cartridge" in lower or re.search(r"fountain\s+filters?\b", lower):
        return True
    if re.search(r"filters?\s+for\s+(?:cat|dog|pet|small)", lower):
        return True
    if any(term in lower for term in ("filter", "cartridge", "replacement", "pump", "spare")):
        if "fountain" in lower and re.search(r"\bwith\s+(?:\d+\s+)?(?:replacement\s+)?filters?\b", lower):
            return False
        return True
    return False


# 跨品类通用配件/周边词：主商品搜索时排除（用户本身搜配件时不排除）
_GENERIC_ACCESSORY_TERMS_CN = (
    "手机壳", "保护套", "保护壳", "钢化膜", "贴膜", "手机膜", "保护膜", "屏幕膜",
    "数据线", "充电器", "充电宝", "耳机", "手机套",
)
_GENERIC_ACCESSORY_RE = re.compile(
    r"\b(?:phone case|case for|phone cover|silicone case|screen protector|tempered glass|"
    r"charging cable|usb cable|wall charger|power bank|earbuds|headphones?)\b",
    flags=re.IGNORECASE,
)


def _query_is_accessory(keyword: str) -> bool:
    kw = (keyword or "").lower()
    return (
        any(t in kw for t in _ACCESSORY_TERMS)
        or any(t in kw for t in _GENERIC_ACCESSORY_TERMS_CN)
        or bool(re.search(r"\b(?:case|cover|protector|film|cable|charger|earbuds|headphones?)\b", kw))
        or "filter" in kw or "replacement" in kw
    )


def _is_generic_accessory_title(title: str) -> bool:
    if any(term in title for term in _GENERIC_ACCESSORY_TERMS_CN):
        return True
    return bool(_GENERIC_ACCESSORY_RE.search(title))


def _norm_price(raw: str) -> Decimal | None:
    s = re.sub(r"\s+", "", raw or "").replace(",", "")
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


class Alibaba1688Crawler(DemoBaseCrawler):
    """1688 频道页报价与供应商解析。"""

    CHANPIN_URL = "https://www.1688.com/chanpin/-{hexkw}.html"

    def search(self, keyword: str, max_results: int = 20) -> list[dict[str, Any]]:
        kw = (keyword or "").strip()
        if not kw:
            return []
        try:
            raw = kw.encode("gbk")
        except UnicodeEncodeError:
            raw = kw.encode("gbk", errors="ignore")
        if not raw:
            self.last_error = "关键词无法编码为 GBK，无法定位 1688 频道页"
            return []
        url = self.CHANPIN_URL.format(hexkw=raw.hex().upper())
        html = self.request_text(url)
        if not html:
            return []
        rows = self.parse_chanpin_html(html)
        if not rows:
            self.last_error = self.last_error or "1688 频道页未解析到商品卡片（可能无该类目或触发风控）"
            return []
        if not _query_is_accessory(kw):
            main_products = [
                r for r in rows
                if not _is_accessory_title(str(r.get("product_title") or ""))
                and not _is_generic_accessory_title(str(r.get("product_title") or ""))
            ]
            if main_products:
                rows = main_products
        # 先按页面相关性取前 N 条，再按价格升序（FR-011）
        selected = rows[:max_results]
        selected.sort(key=lambda r: (r.get("price") is None, Decimal(r["price"]) if r.get("price") else Decimal("0"), r.get("link") or ""))
        return selected

    @staticmethod
    def parse_chanpin_html(html: str) -> list[dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        ld_by_url: dict[str, dict[str, Any]] = {}
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.string or "{}")
            except (TypeError, ValueError):
                continue
            graphs = payload.get("@graph", []) if isinstance(payload, dict) else []
            for graph in graphs:
                if not isinstance(graph, dict) or graph.get("@type") != "ItemList":
                    continue
                for element in graph.get("itemListElement", []):
                    item = element.get("item") if isinstance(element, dict) else None
                    if not isinstance(item, dict):
                        continue
                    link = str(item.get("url") or "").strip()
                    if not link:
                        continue
                    offers = item.get("offers") or {}
                    ld_by_url[link] = {
                        "product_title": str(item.get("name") or "").strip(),
                        "price": str(offers.get("price") or "").strip(),
                        "image": str(item.get("image") or "").strip(),
                    }

        anchor_text: dict[str, str] = {}
        for a in soup.select('a[href*="detail.1688.com/offer/"]'):
            href = str(a.get("href") or "").strip()
            if href.startswith("//"):
                href = "https:" + href
            if not _OFFER_RE.search(href):
                continue
            text = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if len(text) > len(anchor_text.get(href, "")):
                anchor_text[href] = text

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for link, text in anchor_text.items():
            m = _OFFER_RE.search(link)
            offer_id = m.group(1) if m else link
            if offer_id in seen:
                continue
            seen.add(offer_id)
            ld = ld_by_url.get(link, {})
            if not text and not ld:
                continue

            price = _norm_price(str(ld.get("price") or ""))
            if price is None:
                pm = _PRICE_RE.search(text)
                price = _norm_price(pm.group(1)) if pm else None

            title = ld.get("product_title") or ""
            if not title:
                title = _PRICE_RE.split(text)[0].strip()

            moq_match = _MOQ_RE.search(text)
            moq = int(moq_match.group(1)) if moq_match else None
            sales_match = _SALES_RE.search(text)
            rep_match = _REPURCHASE_RE.search(text)
            companies = _COMPANY_RE.findall(text)
            supplier = companies[-1] if companies else None

            results.append(
                {
                    "name": supplier or "未知（1688 频道页未展示供应商名称）",
                    "platform": "1688",
                    "product_title": title,
                    "price": str(price.quantize(Decimal("0.01"))) if price is not None else None,
                    "price_currency": "CNY",
                    "min_order_qty": moq,
                    "shop_rating": None,
                    "revenue": None,
                    "contact": None,
                    "link": link,
                    "sales_text": sales_match.group(1).strip() if sales_match else None,
                    "repurchase_rate_pct": rep_match.group(1) if rep_match else None,
                    "image": ld.get("image") or "",
                    "field_gaps": "1688 频道页不返回店铺评分、营收与联系方式（null，不编造）",
                    "_price_decimal": price,
                }
            )

        for row in results:
            row.pop("_price_decimal", None)
        return results
