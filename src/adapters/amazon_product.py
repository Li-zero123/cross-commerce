"""Amazon 商品详情页只读爬虫（选品调研：类目、竞品详情、评论分析）。

只读访问商品详情页，不绕过反爬：403/验证码直接返回 None，由上层显式降级或回退到搜索卡片数据。
解析字段：标题、价格、品牌、卖家、评分与星级分布（嵌入式 customerReviewSummary）、
五点描述、图片数、视频、A+、Best Sellers Rank、类目面包屑、Amazon「Customers say」评论摘要。
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any

from bs4 import BeautifulSoup

from src.adapters.amazon_crawler import MARKETPLACES, DemoBaseCrawler

_NODE_RE = re.compile(r"[?&]node=(\d+)")
_ASIN_HREF_RE = re.compile(r"/dp/([A-Z0-9]{10})")
_HIST_LABEL_RE = re.compile(r"^(\d)\s*(?:star|星)", re.IGNORECASE)


def _clean_escaped(html: str) -> str:
    return html.replace("\\&quot;", '"').replace("&quot;", '"').replace('\\"', '"')


def _histogram_from_embedded_json(html: str) -> dict[str, str] | None:
    """主商品的星级分布在前端渲染的 k+b64 注入数据中（labelDisplayString + percentage）。"""
    rows: dict[int, float] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            label = node.get("labelDisplayString")
            pct = node.get("percentage")
            if isinstance(label, str) and isinstance(pct, (int, float)):
                m = _HIST_LABEL_RE.match(label.strip())
                if m:
                    rows[int(m.group(1))] = float(pct)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for m in re.finditer(r"k\+b64 ([A-Za-z0-9+/=]+)", html):
        try:
            raw = base64.b64decode(m.group(1))
        except Exception:  # noqa: BLE001
            continue
        if b"labelDisplayString" not in raw:
            continue
        try:
            payload = json.loads(raw.decode("utf-8", errors="ignore"))
        except Exception:  # noqa: BLE001 - 非目标注入数据直接跳过
            continue
        walk(payload)
        if len(rows) == 5:
            break
    if len(rows) != 5:
        return None
    return {str(star): f"{rows[star]:g}" for star in (5, 4, 3, 2, 1)}


def _histogram_from_summary(cleaned: str, page_asin: str | None, dom_count: int | None) -> dict[str, str] | None:
    """回退：嵌入式 customerReviewSummary 仅在与当前 ASIN 或评论数一致时采用，避免误用关联商品数据。"""
    for m in re.finditer(r'customerReviewSummary"\s*:\s*\{', cleaned):
        window = cleaned[m.start():m.start() + 420]
        asin_m = re.search(r'"asin"\s*:\s*"([A-Z0-9]{10})"', window)
        count_m = re.search(r'"count"\s*:\s*(\d+)', window)
        hist_m = re.search(r'histogram"\s*:\s*\{([^{}]*)\}', window)
        if not hist_m:
            continue
        same_asin = bool(page_asin and asin_m and asin_m.group(1) == page_asin)
        same_count = bool(dom_count is not None and count_m and int(count_m.group(1)) == dom_count)
        if not (same_asin or same_count):
            continue
        raw = {k: float(v) for k, v in re.findall(r'"(\w+Star)"\s*:\s*(\d+(?:\.\d+)?)', hist_m.group(1))}
        ordered = {
            5: raw.get("fiveStar", 0.0), 4: raw.get("fourStar", 0.0), 3: raw.get("threeStar", 0.0),
            2: raw.get("twoStar", 0.0), 1: raw.get("oneStar", 0.0),
        }
        total = sum(ordered.values())
        if total <= 0:
            continue
        if abs(total - 100) <= 2:
            pct = ordered
        else:
            pct = {k: v / total * 100 for k, v in ordered.items()}
        return {str(k): f"{pct[k]:g}" for k in (5, 4, 3, 2, 1)}
    return None


def _parse_int_text(text: str) -> int | None:
    s = (text or "").replace(",", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KkMm])?", s)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit in ("K", "k"):
        num *= 1000
    elif unit in ("M", "m"):
        num *= 1_000_000
    return int(round(num))


class AmazonProductCrawler(DemoBaseCrawler):
    """Amazon 商品详情页解析。"""

    def fetch(self, asin: str, marketplace: str = "US") -> dict[str, Any] | None:
        domain = MARKETPLACES.get(marketplace, "com")
        url = f"https://www.amazon.{domain}/dp/{asin}"
        html = self.request_text(url)
        if not html:
            return None
        lowered = html.lower()
        if "captcha" in lowered or "robot check" in lowered or "validatecaptcha" in lowered:
            self.last_error = "商品详情页疑似验证码/Robot Check，未尝试绕过。"
            return None
        data = self.parse_product_html(html)
        if not data or not data.get("title"):
            self.last_error = self.last_error or "商品详情页未解析到标题（页面结构可能变化）"
            return None
        data["asin"] = asin
        data["marketplace"] = marketplace
        data["url"] = url
        return data

    # ---- 解析（静态方法便于离线夹具测试） ----
    @staticmethod
    def parse_product_html(html: str) -> dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")
        cleaned = _clean_escaped(html)
        text = soup.get_text(" ", strip=True)

        title_node = soup.select_one("#productTitle")
        title = title_node.get_text(" ", strip=True) if title_node else ""
        if not title:
            og = soup.select_one('meta[property="og:title"]')
            title = (og.get("content") or "").strip() if og else ""

        price = None
        price_node = soup.select_one(
            "#corePrice_feature_div .a-offscreen, #apex_desktop .a-offscreen, "
            "#corePriceDisplay_desktop_feature_div .a-offscreen, .a-price .a-offscreen"
        )
        if price_node:
            price = price_node.get_text(strip=True) or None

        rating = None
        count = None
        popover = soup.select_one("#acrPopover")
        if popover and popover.get("title"):
            m = re.search(r"([\d.]+)\s+out of 5", str(popover.get("title")))
            if m:
                rating = m.group(1)
        if rating is None:
            m = re.search(r'"rating"\s*:\s*([\d.]+)', cleaned)
            if m:
                rating = m.group(1)
        count_node = soup.select_one("#acrCustomerReviewText")
        if count_node:
            count = _parse_int_text(count_node.get_text(" ", strip=True))
        if count is None:
            m = re.search(r'"count"\s*:\s*(\d+)', cleaned)
            if m:
                count = int(m.group(1))

        asin_input = soup.find("input", {"id": "ASIN"}) or soup.find("input", {"name": "ASIN"})
        page_asin = str(asin_input.get("value")).strip() if asin_input and asin_input.get("value") else None
        histogram = _histogram_from_embedded_json(html) or _histogram_from_summary(cleaned, page_asin, count)

        bullets = []
        for li in soup.select("#feature-bullets li span.a-list-item, #feature-bullets li"):
            t = li.get_text(" ", strip=True)
            if t and t not in bullets and not t.lower().startswith("show more"):
                bullets.append(t[:400])
            if len(bullets) >= 10:
                break

        image_count = len(soup.select("#altImages img"))
        if image_count == 0:
            image_count = len(soup.select("#imageBlock img, #main-image-container img"))

        has_video = bool(
            soup.select_one("#main-video-container, #videoBlock, #vse-related-videos, [data-video-count]")
        ) or bool(re.search(r'"videoCount"\s*:\s*[1-9]', cleaned))
        has_aplus = bool(soup.select_one("#aplus, #aplus_feature_div, .aplus-module, div[data-aplus-module]"))

        breadcrumbs: list[dict[str, str]] = []
        for a in soup.select("#wayfinding-breadcrumbs_feature_div a"):
            name = a.get_text(" ", strip=True)
            if not name:
                continue
            m = _NODE_RE.search(a.get("href", ""))
            breadcrumbs.append({"name": name, "node_id": m.group(1) if m else ""})

        bsr: list[dict[str, Any]] = []
        m = re.search(
            r"Best Sellers Rank:?\s*(.{0,400}?)(?:Customer Reviews|Product information|Product details|Item details|$)",
            text,
        )
        if m:
            snippet = m.group(1)
            for mm in re.finditer(r"#([\d,]+)\s+in\s+([A-Za-z][A-Za-z &'\-/]+?)(?=\s*\(|\s*#|\s*$)", snippet):
                bsr.append({"rank": int(mm.group(1).replace(",", "")), "category": mm.group(2).strip()})

        customers_say = None
        overall = soup.select_one('[data-testid="overall-summary"]')
        if overall:
            customers_say = overall.get_text(" ", strip=True)
        if not customers_say:
            heading = soup.find(string=re.compile(r"^\s*Customers say\s*$"))
            if heading is not None and heading.parent is not None and heading.parent.parent is not None:
                txt = heading.parent.parent.get_text(" ", strip=True)
                customers_say = re.sub(r"^Customers say\s*", "", txt)
        if customers_say:
            customers_say = re.sub(r"\s+", " ", customers_say).strip()[:1200] or None

        brand = None
        byline = soup.select_one("#bylineInfo")
        if byline:
            b = byline.get_text(" ", strip=True)
            b = re.sub(r"^Visit the\s+", "", b)
            b = re.sub(r"\s+Store$", "", b)
            b = re.sub(r"^Brand:\s*", "", b)
            brand = b.strip() or None

        seller = None
        seller_node = soup.select_one("#sellerProfileTriggerId, #merchant-info")
        if seller_node:
            seller = seller_node.get_text(" ", strip=True)[:120] or None

        return {
            "title": title,
            "price": price,
            "rating": rating,
            "review_count": count,
            "histogram": histogram,
            "bullets": bullets,
            "image_count": image_count,
            "has_video": has_video,
            "has_aplus": has_aplus,
            "breadcrumbs": breadcrumbs,
            "bsr": bsr,
            "customers_say": customers_say,
            "brand": brand,
            "seller": seller,
        }
