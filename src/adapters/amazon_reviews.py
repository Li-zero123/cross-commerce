"""Amazon 公开评论页只读爬虫（选品调研 FR-008 逐条评论尝试）。

只读访问公开评论页 `/product-reviews/{asin}/`，不绕过登录、验证码或风控：
- 跳转登录页 / 风控守卫页 / 页面含验证码 → 直接返回 None 并记录原因，由上层显式降级；
- 页面无逐条评论块 → 返回 None 并说明；
- 成功时解析每条评论的星级、标题、正文、日期、是否已验证购买、有用票数与用户昵称。
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from src.adapters.amazon_crawler import MARKETPLACES, DemoBaseCrawler

_BLOCK_MARKERS = ("captcha", "robot check", "validatecaptcha", "enter the characters you see below")
_BLOCK_URL_MARKERS = ("/ap/signin", "/signin", "edgex/guard", "/gp/redirect", "/errors/validatecaptcha")


def parse_reviews_html(html: str, asin: str = "") -> list[dict[str, Any]]:
    """解析公开评论页的逐条评论块（便于离线夹具测试）。"""
    soup = BeautifulSoup(html or "", "html.parser")
    blocks = soup.select('[data-hook="review"], div[id^="customer_review-"], .review')
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for block in blocks:
        rid = str(block.get("id") or block.get("data-review-id") or "").strip()
        if rid and rid in seen:
            continue
        if rid:
            seen.add(rid)

        rating = None
        rating_node = block.select_one(
            '[data-hook="review-star-rating"] .a-icon-alt, '
            '[data-hook="cmps-review-star-rating"] .a-icon-alt, '
            'i[data-hook="review-star-rating"] span, .a-icon-alt'
        )
        if rating_node:
            m = re.search(r"([\d.]+)\s+out of\s+5", rating_node.get_text(" ", strip=True))
            if m:
                rating = m.group(1)
        if rating is None:
            star_node = block.select_one('[data-hook="review-star-rating"], [data-hook="cmps-review-star-rating"]')
            if star_node:
                m = re.search(r"([\d.]+)", str(star_node.get("class") or star_node.get_text(" ", strip=True)))
                if m:
                    rating = m.group(1)

        title_node = block.select_one('[data-hook="review-title"]')
        title = title_node.get_text(" ", strip=True) if title_node else ""
        if title_node:
            # 新版本标题里会拼接星级文本（"4.0 out of 5 stars ..."），去掉前缀
            title = re.sub(r"^[\d.]+\s+out of\s+5\s+stars\s*", "", title, flags=re.IGNORECASE).strip()

        body_nodes = block.select('[data-hook="review-body"] span, [data-hook="review-body"]')
        body_parts: list[str] = []
        for node in body_nodes:
            text = node.get_text(" ", strip=True)
            if text and text not in body_parts:
                body_parts.append(text)
        body = " ".join(body_parts).strip()
        if not body:
            continue

        date_node = block.select_one('[data-hook="review-date"]')
        date_text = date_node.get_text(" ", strip=True) if date_node else None
        verified = bool(block.select_one('[data-hook="avp-badge"]')) or "verified purchase" in block.get_text(" ", strip=True).lower()
        helpful_node = block.select_one('[data-hook="helpful-vote-statement"]')
        helpful = helpful_node.get_text(" ", strip=True) if helpful_node else None
        profile_node = block.select_one(".a-profile-name")
        author = profile_node.get_text(" ", strip=True) if profile_node else None

        rows.append({
            "id": rid or None,
            "asin": asin,
            "rating": rating,
            "title": title[:240],
            "text": body[:2000],
            "date": date_text,
            "verified": verified,
            "helpful": helpful,
            "author": author,
        })
    return rows


def _looks_blocked(html: str, final_url: str) -> str | None:
    url = (final_url or "").lower()
    for marker in _BLOCK_URL_MARKERS:
        if marker in url:
            return f"公开评论页被重定向到登录/风控页（{final_url}），未尝试绕过"
    lowered = (html or "").lower()[:200000]
    for marker in _BLOCK_MARKERS:
        if marker in lowered:
            return f"公开评论页出现验证码/风控校验（{marker}），未尝试绕过"
    return None


class AmazonReviewsCrawler(DemoBaseCrawler):
    """Amazon 公开评论页只读解析。"""

    def fetch(self, asin: str, marketplace: str = "US", max_reviews: int = 5) -> dict[str, Any] | None:
        asin = (asin or "").strip().upper()
        # 常规 ASIN 为 10 位，这里放宽到 8~12 位以兼容测试夹具与非美国站变体
        if not re.fullmatch(r"[A-Z0-9]{8,12}", asin):
            self.last_error = f"ASIN 格式无效：{asin!r}"
            return None
        if max_reviews <= 0:
            return None
        domain = MARKETPLACES.get(marketplace, "com")
        query = urlencode({
            "ie": "UTF8", "reviewerType": "all_reviews", "sortBy": "recent", "pageNumber": 1,
        })
        url = f"https://www.amazon.{domain}/product-reviews/{asin}/?{query}"
        html = self.request_text(url)
        if not html:
            return None
        blocked = _looks_blocked(html, self.last_final_url)
        if blocked:
            self.last_error = blocked
            return None
        rows = parse_reviews_html(html, asin=asin)
        if not rows:
            self.last_error = "公开评论页未解析到逐条评论（评论为空或页面结构变化）"
            return None
        rows = rows[:max_reviews]
        return {
            "asin": asin,
            "marketplace": marketplace,
            "url": url,
            "reviews": rows,
            "parsed_count": len(rows),
        }
