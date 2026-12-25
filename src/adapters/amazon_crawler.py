"""Amazon 搜索爬虫核心适配器（从 docs/爬虫/amazon_crawler_app.py 拆出，去除 Streamlit 耦合）。

只读访问 Amazon 搜索结果页，不绕过反爬；403/404/验证码直接停止并返回空结果，
由上层选品 Agent 按「显式降级」处理。原 docs/爬虫/amazon_crawler_app.py 保留不动。
"""
from __future__ import annotations

import os
import random
import re
import time
from typing import Any
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

MARKETPLACES = {
    "US": "com", "UK": "co.uk", "CA": "ca", "DE": "de", "FR": "fr",
    "IT": "it", "ES": "es", "JP": "co.jp", "AU": "com.au",
}


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except ValueError:
        return default


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except ValueError:
        return default


DEFAULT_TIMEOUT = _env_float("CRAWLER_TIMEOUT", 30.0, 1.0)
DEFAULT_MAX_RETRIES = _env_int("CRAWLER_MAX_RETRIES", 3)
DEFAULT_DELAY = _env_float("CRAWLER_DELAY", 1.0)

_USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
)


class DemoBaseCrawler:
    """通用 HTTP 请求、重试与诊断状态。"""

    TIMEOUT = DEFAULT_TIMEOUT
    MAX_RETRIES = DEFAULT_MAX_RETRIES
    BASE_DELAY = DEFAULT_DELAY

    def __init__(self) -> None:
        self._client: httpx.Client | None = None
        self.last_status: int | None = None
        self.last_response_bytes = 0
        self.last_final_url = ""
        self.last_error = ""
        self.request_attempts = 0
        self.last_total_results: int | None = None

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=self.TIMEOUT,
                follow_redirects=True,
                headers={
                    "User-Agent": random.choice(_USER_AGENTS),
                    "Accept": "text/html,application/json,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate",
                },
            )
        return self._client

    def _delay(self) -> None:
        time.sleep(self.BASE_DELAY + random.uniform(0, 1.0))

    def request_text(self, url: str) -> str | None:
        client = self._get_client()
        self.last_error = ""
        self.request_attempts = 0
        for attempt in range(self.MAX_RETRIES):
            try:
                self.request_attempts += 1
                response = client.get(url)
                self.last_status = response.status_code
                self.last_response_bytes = len(response.content)
                self.last_final_url = str(response.url)
                if response.status_code == 200:
                    return response.text
                body_hint = BeautifulSoup(response.text[:12000], "html.parser").get_text(" ", strip=True)
                body_hint = re.sub(r"\s+", " ", body_hint)[:220]
                self.last_error = (
                    f"HTTP {response.status_code}: {response.reason_phrase}"
                    + (f"；响应摘要：{body_hint}" if body_hint else "")
                )
                if response.status_code in (403, 404):
                    return None
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                if attempt == self.MAX_RETRIES - 1:
                    return None
                time.sleep(2**attempt)
            self._delay()
        return None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "DemoBaseCrawler":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class AmazonSearchCrawler(DemoBaseCrawler):
    """Amazon 搜索结果解析。"""

    def _parse_search_html(self, html: str, marketplace: str) -> list[dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select(
            'div[data-component-type="s-search-result"], div.s-result-item[data-asin]'
        )
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        domain = MARKETPLACES.get(marketplace, "com")
        base_url = f"https://www.amazon.{domain}"
        for card in cards:
            asin = (card.get("data-asin") or "").strip()
            if not asin or asin in seen:
                continue
            seen.add(asin)
            title_node = card.select_one("h2 a span") or card.select_one("h2 span")
            link_node = card.select_one("h2 a")
            title = title_node.get_text(" ", strip=True) if title_node else ""
            price_offscreen = card.select_one(".a-price .a-offscreen")
            price_whole = card.select_one(".a-price .a-price-whole")
            price_fraction = card.select_one(".a-price .a-price-fraction")
            price_symbol = card.select_one(".a-price .a-price-symbol")
            price = ""
            if price_offscreen and price_offscreen.get_text(strip=True):
                # 优先取完整无障碍价（如 "$76.49"），避免 whole/fraction 拼接产生 "76..49"
                text_price = price_offscreen.get_text(strip=True)
                price = text_price if any(ch.isdigit() for ch in text_price) else ""
            if not price and price_whole:
                whole = price_whole.get_text(strip=True).replace(",", "").rstrip(".")
                fraction = price_fraction.get_text(strip=True).lstrip(".") if price_fraction else ""
                price = whole + (("." + fraction) if fraction else "")
                if price_symbol:
                    price = price_symbol.get_text(strip=True) + price
            image_node = card.select_one("img.s-image")
            image_url = ""
            if image_node:
                image_url = (
                    image_node.get("src")
                    or image_node.get("data-src")
                    or image_node.get("data-a-dynamic-image")
                    or ""
                )
                if image_url.startswith("{"):
                    image_url = ""
            rating_node = card.select_one("span.a-icon-alt")
            rating = rating_node.get_text(" ", strip=True) if rating_node else ""
            review_node = card.select_one(
                'a[href*="#customerReviews"] span, span[aria-label*="ratings"]'
            )
            reviews = review_node.get_text(" ", strip=True) if review_node else ""
            href = ""
            if link_node and link_node.get("href"):
                href = str(link_node["href"])
                if href.startswith("/"):
                    href = base_url + href
            if not title:
                continue
            results.append(
                {
                    "ASIN": asin,
                    "商品标题": title,
                    "商品图片": image_url,
                    "价格": price,
                    "评分": rating,
                    "评论数": reviews,
                    "商品链接": href,
                }
            )
        return results

    def search(self, keyword: str, marketplace: str = "US", limit: int = 10) -> list[dict[str, Any]]:
        domain = MARKETPLACES.get(marketplace, "com")
        self.last_search_url = f"https://www.amazon.{domain}/s?k={quote_plus(keyword)}&ref=nb_sb_noss"
        self.last_total_results = None
        rows: list[dict[str, Any]] = []
        for attempt in range(2):
            html = self.request_text(self.last_search_url)
            if not html:
                return []
            lowered = html.lower()
            if "captcha" in lowered or "robot check" in lowered:
                self.last_error = "页面疑似验证码/Robot Check，未尝试绕过。"
                return []
            rows = self._parse_search_html(html, marketplace)
            if rows:
                break
            if attempt == 0:
                self._delay()
        if not rows:
            self.last_error = (
                f"Amazon 搜索页未解析到商品卡片（HTTP {self.last_status}，响应 {self.last_response_bytes} 字节；"
                "可能被限流返回空壳页或该站点无结果）"
            )
            return []
        count_match = re.search(r"of\s+over\s+([\d,]+)\s+results", html) or re.search(
            r"of\s+([\d,]+)\s+results", html
        )
        if count_match:
            try:
                self.last_total_results = int(count_match.group(1).replace(",", ""))
            except ValueError:
                self.last_total_results = None
        return rows[:limit]


def search_url(keyword: str, marketplace: str = "US") -> str:
    domain = MARKETPLACES.get(marketplace, "com")
    return f"https://www.amazon.{domain}/s?k={quote_plus(keyword)}&ref=nb_sb_noss"
