"""Amazon 搜索建议（Autocomplete）只读爬虫，用于选品调研关键词研究（FR-009）。

数据来源：completion.amazon.com 的公开搜索建议接口（与 Amazon 搜索框联想同源）。
不提供真实搜索量；仅返回联想词列表，由规则层按词数等启发式估算竞争度与 CPC。
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

from src.adapters.amazon_crawler import DemoBaseCrawler

MID_BY_MARKETPLACE = {
    "US": "ATVPDKIKX0DER",
    "UK": "A1F83G8C2ARO7P",
    "DE": "A1PA6795UKMFR9",
    "JP": "A1VC38T7YXB528",
    "CA": "A2EUQ1WTGCTBG2",
}
ENDPOINT = "https://completion.amazon.com/api/2017/suggestions"


class AmazonAutocompleteCrawler(DemoBaseCrawler):
    """Amazon 搜索建议解析；单次最多 4 个请求（种子、种子+空格、最多 2 个字母补全）。"""

    def _query(self, prefix: str, marketplace: str) -> list[str]:
        params = {
            "limit": 11,
            "prefix": prefix,
            "suggestion-type": "KEYWORD",
            "alias": "aps",
            "mid": MID_BY_MARKETPLACE.get(marketplace, MID_BY_MARKETPLACE["US"]),
            "client-info": "amazon-search-ui",
        }
        body = self.request_text(f"{ENDPOINT}?{urlencode(params)}")
        if body is None:
            return []
        try:
            payload: Any = json.loads(body)
        except (TypeError, ValueError):
            self.last_error = "Autocomplete 返回非 JSON"
            return []
        suggestions = payload.get("suggestions") if isinstance(payload, dict) else None
        if not isinstance(suggestions, list):
            self.last_error = "Autocomplete 响应缺少 suggestions 字段"
            return []
        values = []
        for item in suggestions:
            if isinstance(item, dict) and item.get("value"):
                values.append(str(item["value"]).strip())
        return values

    def suggest(self, keyword: str, marketplace: str = "US", max_keywords: int = 20) -> list[str]:
        prefix = (keyword or "").strip()
        if not prefix or max_keywords <= 0:
            return []
        results: list[str] = []
        seen: set[str] = set()

        def _absorb(values: list[str]) -> None:
            for v in values:
                key = v.lower()
                if v and key not in seen:
                    seen.add(key)
                    results.append(v)

        _absorb(self._query(prefix, marketplace))
        if results and len(results) < max_keywords:
            self._delay()
            _absorb(self._query(prefix + " ", marketplace))
        # 结果不足时按后缀首字母做最多 2 次补全，扩展长尾词
        if results and 0 < len(results) < min(max_keywords, 12):
            letters: list[str] = []
            for v in results:
                tail = v[len(prefix):].strip() if v.lower().startswith(prefix.lower()) else ""
                if tail and tail.split()[0][0].islower() and tail.split()[0][0] not in letters:
                    letters.append(tail.split()[0][0])
            for ch in sorted(letters)[:2]:
                if len(results) >= max_keywords:
                    break
                self._delay()
                _absorb(self._query(f"{prefix} {ch}", marketplace))
        return results[:max_keywords]
