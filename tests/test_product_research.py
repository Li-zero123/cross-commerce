"""选品调研九步 Pipeline、爬虫适配器与规则测试（离线夹具，不访问外网）。"""
import base64
import json
from decimal import Decimal

import pandas as pd
import pytest

from src.adapters.amazon_autocomplete import AmazonAutocompleteCrawler
from src.adapters.amazon_crawler import AmazonSearchCrawler, search_url
from src.adapters.amazon_product import (
    AmazonProductCrawler,
    _histogram_from_embedded_json,
    _histogram_from_summary,
)
from src.adapters.google_trends import GoogleTrendsProvider, timeframe_to_pytrends
from src.adapters.supplier_1688 import (
    Alibaba1688Crawler,
    _is_accessory_title,
    _is_generic_accessory_title,
    _query_is_accessory,
)
from src.agents.product_research import (
    ProductResearchAgent,
    ResearchRequest,
    suggest_reference_params,
)
from src.rules.product_research import (
    STAGES,
    analyze_competitors,
    analyze_keywords,
    analyze_market,
    analyze_reviews,
    analyze_suppliers,
    analyze_trend,
    build_category_tree,
    build_research_report,
    compute_profit,
    degraded_stage,
    parse_price,
    parse_rating,
    parse_review_count,
    score_product,
    should_abort_on_profit,
    should_abort_on_trend,
)

SAMPLE_HTML = """
<html><body>
<div data-component-type="s-search-result" data-asin="B0PET001">
  <h2><a href="/dp/B0PET001"><span>Pet Water Fountain 2L Upgraded New</span></a></h2>
  <div class="a-price"><span class="a-price-symbol">$</span><span class="a-price-whole">29</span><span class="a-price-fraction">99</span></div>
  <span class="a-icon-alt">4.5 out of 5 stars</span>
  <a href="#customerReviews"><span>1,234</span></a>
  <img class="s-image" src="https://img.test/1.jpg"/>
</div>
<div data-component-type="s-search-result" data-asin="B0PET002">
  <h2><a href="/dp/B0PET002"><span>Quiet Cat Water Dispenser</span></a></h2>
  <div class="a-price"><span class="a-price-symbol">$</span><span class="a-price-whole">39</span><span class="a-price-fraction">50</span></div>
  <span class="a-icon-alt">4.0 out of 5 stars</span>
  <span aria-label="456 ratings">456</span>
</div>
<div data-component-type="s-search-result" data-asin="B0PET001">
  <h2><a href="/dp/B0PET001"><span>Duplicate ASIN</span></a></h2>
</div>
</body></html>
"""

SAMPLE_PRODUCT_FIXTURE = """
<html><head><title>Pet Fountain</title></head><body>
<span id="productTitle">Pet Water Fountain 2L Ultra Quiet Stainless Steel Cat Water Dispenser with Filter and LED Light for Cats and Small Dogs</span>
<div id="corePrice_feature_div"><span class="a-offscreen">$29.99</span></div>
<span id="acrPopover" title="4.5 out of 5 stars"></span>
<span id="acrCustomerReviewText">1,234 ratings</span>
<script>var x = &quot;productDetails&quot;:{&quot;customerReviewSummary&quot;:{&quot;rating&quot;:4.5,&quot;count&quot;:1234,&quot;histogram&quot;:{&quot;oneStar&quot;:8,&quot;twoStar&quot;:3,&quot;threeStar&quot;:5,&quot;fourStar&quot;:13,&quot;fiveStar&quot;:71}}};</script>
<div id="feature-bullets"><ul>
  <li><span class="a-list-item">Quiet pump under 30dB</span></li>
  <li><span class="a-list-item">Easy to clean stainless steel tank</span></li>
  <li><span class="a-list-item">2L capacity for cats and small dogs</span></li>
  <li><span class="a-list-item">Replaceable filter included</span></li>
  <li><span class="a-list-item">USB-C powered</span></li>
</ul></div>
<div id="altImages"><img/><img/><img/><img/><img/><img/><img/></div>
<div id="videoBlock"></div>
<div class="aplus-module"></div>
<div id="wayfinding-breadcrumbs_feature_div">
  <a href="/b?node=2619533011">Pet Supplies</a>
  <a href="/b?node=2975241011">Cats</a>
  <a href="/b?node=2975259011">Feeding &amp; Watering Supplies</a>
  <a href="/b?node=2975263011">Fountains</a>
</div>
<div>Best Sellers Rank: #1,121 in Pet Supplies (See Top 100 in Pet Supplies) #5 in Cat Fountains Customer Reviews: 4.5 out of 5 stars</div>
<div data-testid="overall-summary">Customers find this cat water fountain super quiet and easy to clean. Some customers report the pump stopped working after a few months.</div>
<a id="bylineInfo">Visit the PETFLOW Store</a>
<span id="sellerProfileTriggerId">PETFLOW LLC</span>
<a href="/gp/bestsellers/pet-supplies/2975263011/ref=zg">Cat Fountains</a>
</body></html>
"""

SAMPLE_1688_FIXTURE = """
<html><head><title>宠物饮水机批发</title></head><body>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"ItemList","itemListElement":[
 {"@type":"ListItem","position":1,"item":{"@type":"Product","name":"Pet Water Fountain 2L","url":"https://detail.1688.com/offer/111.html","image":"https://img/1.jpg","offers":{"@type":"Offer","price":"35.00","priceCurrency":"CNY"}}},
 {"@type":"ListItem","position":2,"item":{"@type":"Product","name":"Smart Pet Fountain 2.5L","url":"https://detail.1688.com/offer/222.html","image":"https://img/2.jpg","offers":{"@type":"Offer","price":"28.50","priceCurrency":"CNY"}}},
 {"@type":"ListItem","position":3,"item":{"@type":"Product","name":"Stainless Pet Fountain","url":"https://detail.1688.com/offer/333.html","image":"https://img/3.jpg","offers":{"@type":"Offer","price":"40.00","priceCurrency":"CNY"}}}
]}]}
</script>
<a href="https://detail.1688.com/offer/111.html">Pet Water Fountain 2L ¥ 35 .00 2件起订 48小时发货 义乌市某某宠物用品有限公司 回头率: 36%</a>
<a href="https://detail.1688.com/offer/222.html">Smart Pet Fountain 2.5L ¥ 28 .50 10件起订 48小时发货 广州市某某科技有限公司 回头率: 30%</a>
<a href="https://detail.1688.com/offer/333.html">Stainless Pet Fountain ¥ 40 .00 已售100+件 48小时发货 深圳市某某商行</a>
</body></html>
"""

def sample_product_detail(asin: str = "B0PET001", *, brand: str = "PETFLOW") -> dict:
    detail = AmazonProductCrawler.parse_product_html(SAMPLE_PRODUCT_FIXTURE)
    detail.update({"asin": asin, "marketplace": "US", "url": f"https://www.amazon.com/dp/{asin}", "brand": brand})
    return detail


def second_product_detail() -> dict:
    detail = sample_product_detail("B0PET002", brand="QUIETCO")
    detail.update({
        "rating": "4.0", "review_count": 456,
        "histogram": {"5": "50", "4": "20", "3": "10", "2": "10", "1": "10"},
        "bsr": [{"rank": 3210, "category": "Pet Supplies"}],
        "breadcrumbs": [
            {"name": "Pet Supplies", "node_id": "2619533011"},
            {"name": "Cats", "node_id": "2975241011"},
            {"name": "Feeding & Watering Supplies", "node_id": "2975259011"},
            {"name": "Fountains", "node_id": "2975263011"},
        ],
        "customers_say": "Customers say the fountain is quiet but some units started leaking after a month.",
        "title": "Quiet Cat Water Dispenser",
    })
    return detail


def sample_1688_offers() -> list[dict]:
    return Alibaba1688Crawler.parse_chanpin_html(SAMPLE_1688_FIXTURE)


def sample_keyword_suggestions() -> list[str]:
    return [
        "pet water fountain", "pet water fountain filter", "pet water fountain stainless steel",
        "pet water fountain pump", "pet water fountain for cats", "pet water fountain for large dogs",
        "pet water fountain filter replacement", "pet water fountain cleaner",
    ]


class FakeAmazon:
    last_error = ""
    last_status = 200
    request_attempts = 1
    last_total_results = 8000

    def __init__(self, products=None, error=""):
        self.products = products if products is not None else AmazonSearchCrawler()._parse_search_html(SAMPLE_HTML, "US")
        self.last_error = error
        self.calls = 0

    def search(self, keyword, marketplace="US", limit=10):
        self.calls += 1
        return self.products[:limit]


class FakeProduct:
    last_error = ""

    def __init__(self, details=None, error=""):
        self.details = details if details is not None else {
            "B0PET001": sample_product_detail("B0PET001"),
            "B0PET002": second_product_detail(),
        }
        self.last_error = error
        self.calls = 0

    def fetch(self, asin, marketplace="US"):
        self.calls += 1
        return self.details.get(asin)


class FakeAutocomplete:
    last_error = ""

    def __init__(self, suggestions=None, error=""):
        self.suggestions = suggestions if suggestions is not None else sample_keyword_suggestions()
        self.last_error = error
        self.calls = 0

    def suggest(self, keyword, marketplace="US", max_keywords=20):
        self.calls += 1
        return self.suggestions[:max_keywords]


class FakeSupplier:
    last_error = ""

    def __init__(self, offers=None, error=""):
        self.offers = offers if offers is not None else sample_1688_offers()
        self.last_error = error
        self.calls = 0

    def search(self, keyword, max_results=20):
        self.calls += 1
        return self.offers[:max_results]


class FakeTrends:
    last_error = None

    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.last_error = error
        self.calls = 0

    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        self.calls += 1
        if self.last_error:
            raise self.last_error
        return self.payload


class FakeReviews:
    last_error = ""

    def __init__(self, payloads=None, error=""):
        self.payloads = payloads or {}
        self.last_error = error
        self.calls = 0

    def fetch(self, asin, marketplace="US", max_reviews=5):
        self.calls += 1
        if self.last_error:
            return None
        items = self.payloads.get(asin)
        if not items:
            return None
        return {
            "asin": asin, "marketplace": marketplace,
            "url": f"https://www.amazon.com/product-reviews/{asin}/",
            "reviews": items[:max_reviews], "parsed_count": len(items[:max_reviews]),
        }


def sample_actual_reviews():
    return [
        {"asin": "B0PET001", "rating": "5.0", "title": "Super quiet", "text": "Very quiet pump and easy to clean.",
         "date": "Reviewed on Nov 1, 2026", "verified": True, "helpful": None},
        {"asin": "B0PET001", "rating": "4.0", "title": "Great value", "text": "Works well for cats, easy to assemble.",
         "date": "Reviewed on Nov 3, 2026", "verified": True, "helpful": None},
        {"asin": "B0PET001", "rating": "1.0", "title": "Pump stopped working",
         "text": "The pump stopped working after two weeks and started leaking.", "date": "Reviewed on Oct 2, 2026",
         "verified": True, "helpful": None},
        {"asin": "B0PET002", "rating": "5.0", "title": "Cats love it", "text": "Cats love it, very quiet and easy to use.",
         "date": "Reviewed on Sep 9, 2026", "verified": False, "helpful": None},
        {"asin": "B0PET002", "rating": "3.0", "title": "Okay", "text": "Average, filter cost is a bit high.",
         "date": "Reviewed on Aug 9, 2026", "verified": True, "helpful": None},
    ]


def _trend_payload(direction="up"):
    return {
        "direction": direction, "growth": 25.0 if direction == "up" else -25.0,
        "yoy_growth": 25.0 if direction == "up" else -25.0,
        "peak_months": [{"rank": 1, "month": 7, "year": 2026, "label": "2026-07", "value": 90.0}],
        "data": [{"date": "2026-01", "value": 40.0}, {"date": "2026-07", "value": 90.0}],
        "formula": "(60.0 - 40.0) / 40.0 × 100 = 50%",
        "evidence": {"earlier_avg": 40.0, "recent_avg": 60.0},
        "source": "Google Trends（美国）", "confidence": "Medium",
        "data_timestamp": "2026-12-24T00:00:00Z",
    }


def test_amazon_crawler_parses_html_and_dedupes_asin():
    crawler = AmazonSearchCrawler()
    rows = crawler._parse_search_html(SAMPLE_HTML, "US")
    assert len(rows) == 2
    assert rows[0]["ASIN"] == "B0PET001"
    assert rows[0]["价格"] == "$29.99"
    assert rows[0]["商品链接"] == "https://www.amazon.com/dp/B0PET001"
    assert search_url("pet water fountain", "US") == "https://www.amazon.com/s?k=pet+water+fountain&ref=nb_sb_noss"
    assert parse_price("$1,234.56") == Decimal("1234.56")
    assert parse_rating("4.5 out of 5 stars") == Decimal("4.5")
    assert parse_review_count("1,234 ratings") == 1234


def test_amazon_crawler_parses_total_results():
    crawler = AmazonSearchCrawler()
    html = "<html><body>1-48 of over 8,000 results for pet water fountain</body></html>"
    import re
    m = re.search(r"of\s+over\s+([\d,]+)\s+results", html)
    assert int(m.group(1).replace(",", "")) == 8000


def test_parse_review_count_handles_k_m_and_parens():
    assert parse_review_count("(8)") == 8
    assert parse_review_count("(1.5K)") == 1500
    assert parse_review_count("(2.3M)") == 2300000
    assert parse_review_count("(96)") == 96
    assert parse_review_count("1,234 ratings") == 1234
    assert parse_review_count(None) is None
    assert parse_review_count("暂无") is None


def test_amazon_product_parser_extracts_detail_fields():
    detail = AmazonProductCrawler.parse_product_html(SAMPLE_PRODUCT_FIXTURE)
    assert detail["title"].startswith("Pet Water Fountain 2L Ultra Quiet")
    assert detail["price"] == "$29.99"
    assert detail["rating"] == "4.5" and detail["review_count"] == 1234
    assert detail["histogram"] == {"5": "71", "4": "13", "3": "5", "2": "3", "1": "8"}
    assert len(detail["bullets"]) == 5
    assert detail["image_count"] == 7 and detail["has_video"] and detail["has_aplus"]
    assert [b["name"] for b in detail["breadcrumbs"]] == [
        "Pet Supplies", "Cats", "Feeding & Watering Supplies", "Fountains"
    ]
    assert detail["breadcrumbs"][-1]["node_id"] == "2975263011"
    assert detail["bsr"] == [
        {"rank": 1121, "category": "Pet Supplies"}, {"rank": 5, "category": "Cat Fountains"}
    ]
    assert "pump stopped working" in detail["customers_say"]
    assert detail["brand"] == "PETFLOW"
    assert detail["seller"] == "PETFLOW LLC"


def test_histogram_prefers_main_product_and_rejects_related_summary():
    rows = [{"k-data": {"row": {"labelDisplayString": f"{star} star", "percentage": pct}}}
            for star, pct in ((5, 70), (4, 9), (3, 6), (2, 4), (1, 11))]
    token = base64.b64encode(json.dumps({"k-data": {"rows": rows}}, ensure_ascii=False).encode()).decode()
    html = f'<div data-testid="ratings-histogram-rows"><!-- k-injected k+b64 {token} --></div>'
    assert _histogram_from_embedded_json(html) == {"5": "70", "4": "9", "3": "6", "2": "4", "1": "11"}

    cleaned = ('"customerReviewSummary":{"rating":4.3,"count":6137,"asin":"B0OTHER0000",'
               '"histogram":{"oneStar":8,"twoStar":3,"threeStar":5,"fourStar":13,"fiveStar":71}}')
    assert _histogram_from_summary(cleaned, "B0PAGE0000", 9906) is None  # 关联商品数据不得冒用
    matched = cleaned.replace("B0OTHER0000", "B0PAGE0000")
    assert _histogram_from_summary(matched, "B0PAGE0000", 9906)["5"] == "71"


def test_autocomplete_parses_suggestions_and_dedupes():
    crawler = AmazonAutocompleteCrawler()
    crawler._delay = lambda: None  # type: ignore[method-assign]
    payload = json.dumps({"suggestions": [
        {"value": "pet water fountain"}, {"value": "pet water fountain filter"}, {"value": "pet water fountain"},
    ]})
    crawler.request_text = lambda url: payload  # type: ignore[method-assign]
    assert crawler.suggest("pet water fountain", "US", 10)[:3] == ["pet water fountain", "pet water fountain filter"]
    crawler.last_error = "x"
    crawler.request_text = lambda url: None  # type: ignore[method-assign]
    assert crawler.suggest("pet water fountain", "US", 10) == []


def test_1688_parser_extracts_offers_and_fields():
    rows = Alibaba1688Crawler.parse_chanpin_html(SAMPLE_1688_FIXTURE)
    assert [r["price"] for r in rows] == ["35.00", "28.50", "40.00"]  # 解析保持页面顺序
    assert rows[0]["name"] == "义乌市某某宠物用品有限公司"
    assert rows[0]["min_order_qty"] == 2 and rows[0]["repurchase_rate_pct"] == "36"
    assert rows[1]["min_order_qty"] == 10 and rows[1]["price"] == "28.50"
    assert rows[2]["min_order_qty"] is None
    assert rows[2]["sales_text"] == "100+件"
    assert rows[0]["shop_rating"] is None and rows[0]["revenue"] is None and rows[0]["contact"] is None
    assert rows[0]["link"] == "https://detail.1688.com/offer/111.html"


def test_accessory_title_filter_keeps_main_fountain_products():
    assert _is_accessory_title("宠物饮水机滤芯圆形弧形棉厂家批发") is True
    assert _is_accessory_title("Amazon's best-selling pet water fountain filter") is True
    assert _is_accessory_title("Pet Water Fountain Replacement Pump") is True
    assert _is_accessory_title("Automatic Cat Water Fountain Filter Cartridge for Cats with LED") is True
    assert _is_accessory_title("Cat Water Fountain Stainless Steel with 3 Replacement Filters") is False
    assert _is_accessory_title("跨境宠物饮水机猫咪自动循环过滤智能喂水器") is False


def test_keyword_analysis_groups_and_estimate_labels():
    res = analyze_keywords(sample_keyword_suggestions(), "pet water fountain", max_keywords=20)
    assert res.status == "ok" and res.degraded is False
    data = res.data
    assert data["keyword_count"] == 8
    first = data["keywords"][0]
    assert first["keyword"] == "pet water fountain"
    assert first["competition_level"] == "medium"  # 3 词 → 中等
    assert first["search_volume_is_estimate"] is True and "估算" in first["search_volume_basis"]
    assert first["suggested_cpc"] == "0.80"
    by_kw = {k["keyword"]: k for k in data["keywords"]}
    assert by_kw["pet water fountain pump"]["competition_level"] == "medium"  # 4 词 → 中等
    assert by_kw["pet water fountain for cats"]["competition_level"] == "low"  # 5 词 → 低
    assert by_kw["pet water fountain stainless steel"]["competition_level"] == "low"
    assert by_kw["pet water fountain stainless steel"]["is_long_tail"] is True
    assert by_kw["pet water fountain filter"]["is_long_tail"] is True  # 4 词 → 长尾
    assert by_kw["pet water fountain"]["is_long_tail"] is False  # 3 词 → 非长尾
    assert "pet water fountain" in data["groups"]["core"]
    assert "pet water fountain stainless steel" in data["groups"]["low_competition"]


def test_keyword_analysis_degrades_without_suggestions():
    res = analyze_keywords([], "宠物饮水机")
    assert res.degraded is True and res.confidence == "Low"
    assert res.data["keywords"] == [] and res.data["keyword_count"] == 0
    assert "未获取到" in res.missing_reason


def test_supplier_analysis_sorts_filters_and_marks_gaps():
    rows = sample_1688_offers()
    res = analyze_suppliers(rows, keyword="pet water fountain")
    assert res.status == "ok"
    assert [r["price"] for r in res.data["suppliers"]] == ["28.50", "35.00", "40.00"]  # 按价格升序
    assert res.data["price_range"] == ["28.50", "40.00"]
    assert res.data["median_moq"] == 6
    filtered = analyze_suppliers(rows, keyword="x", max_price_cny="30", max_moq=10)
    assert filtered.data["supplier_count"] == 1 and filtered.data["filtered_out"] == 2
    assert filtered.data["suppliers"][0]["price"] == "28.50"
    empty_filtered = analyze_suppliers(rows, keyword="x", max_price_cny="1")
    assert empty_filtered.status == "ok" and empty_filtered.data["supplier_count"] == 0
    assert analyze_suppliers([], keyword="x").degraded is True


def test_category_tree_from_breadcrumbs_and_bsr():
    detail = sample_product_detail("B0PET001")
    res = build_category_tree(detail, keyword="pet water fountain", marketplace="US", total_results=8000)
    assert res.status == "ok" and res.data["node_count"] == 4
    root = res.data["category_tree"][0]
    assert root["name"] == "Pet Supplies" and root["level"] == 1 and root["bsr_baseline"] == 1121
    cats = root["children"][0]
    watering = cats["children"][0]
    leaf = watering["children"][0]
    assert leaf["name"] == "Fountains" and leaf["level"] == 4
    assert leaf["bsr_baseline"] == 5 and leaf["category_size_estimate"] == 8000
    assert res.data["bsr_baseline"] == {"rank": 1121, "category": "Pet Supplies"}
    assert "top_products" not in res.data
    assert build_category_tree(None, keyword="x", marketplace="US").degraded is True


def test_market_and_competitor_stats_with_details():
    products = AmazonSearchCrawler()._parse_search_html(SAMPLE_HTML, "US")
    market = analyze_market(products)
    assert market.status == "ok" and market.data["sample_size"] == 2
    assert market.data["price_stats"]["mean"] == "34.75"
    assert market.data["brand_concentration"] is None
    assert "无品牌字段" in market.data["brand_note"]

    details = {"B0PET001": sample_product_detail("B0PET001"), "B0PET002": second_product_detail()}
    enriched = analyze_market(products, details=details, total_results=8000)
    assert enriched.data["total_results"] == 8000
    assert enriched.data["brand_count"] == 2 and enriched.data["brand_concentration"] == "100.00"
    assert enriched.data["brand_sample_size"] == 2

    comp = analyze_competitors(products)
    assert comp.status == "ok" and comp.data["asins"] == ["B0PET001", "B0PET002"]
    assert comp.data["price_range"] == ["29.99", "39.50"]
    assert comp.data["listing_quality_avg"] is None and comp.confidence == "Low"
    assert all(r["listing_quality_score"] is None for r in comp.data["competitors"])
    comp2 = analyze_competitors(products, details=details)
    assert comp2.data["detail_coverage"] == "2/2"
    first = comp2.data["competitors"][0]
    assert first["detail_status"] == "ok" and first["brand"] == "PETFLOW"
    assert first["bsr_primary"] == {"rank": 1121, "category": "Pet Supplies"}
    assert first["estimated_monthly_sales"] == 448  # 15000 / sqrt(1121)
    assert first["listing_quality_score"] == 100  # 标题/5 点/7 图/视频/A+/价格 全满
    assert first["quality_parts"]["aplus"] == 10


def test_review_analysis_with_details_histogram_and_summary():
    products = AmazonSearchCrawler()._parse_search_html(SAMPLE_HTML, "US")
    details = {"B0PET001": sample_product_detail("B0PET001"), "B0PET002": second_product_detail()}
    res = analyze_reviews(products, context_asins=["B0PET001", "B0PET002"], details=details)
    assert res.status == "ok" and res.confidence == "Medium"
    data = res.data
    assert data["text_analysis_status"] == "ok"
    # 加权：(84×1234 + 70×456)/1690 ≈ 80.22；各星级先 quantize 后相加 65.33+14.89
    assert data["sentiment"]["positive"] == "80.22"
    assert data["sentiment"]["neutral"] == "6.35" and data["sentiment"]["negative"] == "13.43"
    assert data["pros"] and data["pains"]
    pains = {p["label"]: p for p in data["pains"]}
    assert "水泵/电机故障" in pains and "漏水/渗水" in pains
    assert any("水泵/电机故障" in s for s in data["improvements"])
    assert len(data["review_summaries"]) == 2


def test_review_partial_access_without_details_falls_back_to_cards():
    products = AmazonSearchCrawler()._parse_search_html(SAMPLE_HTML, "US")
    res = analyze_reviews(products, context_asins=["B0PET001", "B0PET002"])
    assert res.status == "ok" and res.degraded is False
    assert res.data["avg_rating"] == "4.25"
    assert res.data["review_total"] == 1690
    assert res.data["rating_distribution"] == {"4.5-5.0": 1, "3.5-4.49": 1, "2.5-3.49": 0, "<2.5": 0}
    assert res.data["text_analysis_status"] == "degraded"
    assert res.data["sentiment"] is None and res.data["pros"] == [] and res.data["pains"] == []
    assert res.confidence == "Low"


def test_amazon_crawler_does_not_bypass_captcha_or_403():
    crawler = AmazonSearchCrawler()
    crawler.MAX_RETRIES = 1
    crawler.BASE_DELAY = 0.0

    class _Resp:
        status_code = 200
        content = b"<html>robot check</html>"
        text = "<html>robot check</html>"
        url = "https://www.amazon.com/s?k=x"
        reason_phrase = "OK"

    crawler._client = type("C", (), {"get": lambda self, url: _Resp(), "close": lambda self: None})()
    assert crawler.search("x", "US") == []
    assert "验证码" in crawler.last_error
    crawler.close()


def test_google_trends_direction_thresholds_and_peak():
    provider = GoogleTrendsProvider()
    assert timeframe_to_pytrends("12m") == "today 12-m"
    rising = pd.Series([30, 35, 40, 45, 50, 55], index=pd.date_range("2026-01-01", periods=6, freq="MS"))
    falling = pd.Series([55, 50, 45, 40, 35, 30], index=pd.date_range("2026-01-01", periods=6, freq="MS"))
    flat = pd.Series([50, 51, 49, 50, 50, 51], index=pd.date_range("2026-01-01", periods=6, freq="MS"))
    assert provider.compute_from_series(rising, "k")["direction"] == "up"
    assert provider.compute_from_series(falling, "k")["direction"] == "down"
    assert provider.compute_from_series(flat, "k")["direction"] == "stable"
    assert provider.compute_from_series(pd.Series([], dtype=float), "k") is None
    res = provider.compute_from_series(rising, "k")
    assert res["confidence"] == "Medium" and res["peak_months"][0]["value"] == 55.0


def test_profit_rule_table_and_abort_threshold():
    ok = compute_profit()
    assert ok.status == "ok"
    assert ok.data["commission_usd"] == "4.50"
    assert ok.data["fba_fulfillment_usd"] == "3.22"
    assert ok.data["tariff_usd"] == "0.53"
    assert ok.data["net_profit_usd"] == "10.99"
    assert ok.data["margin_pct"] == "36.65"
    assert not should_abort_on_profit(ok)
    bad = compute_profit({"price_usd": "15.00", "unit_cost_usd": "12.00"})
    assert should_abort_on_profit(bad) and bad.data["below_target"] is True
    with pytest.raises(ValueError):
        compute_profit({"size_tier": "unknown"})


def test_full_pipeline_without_optional_sources_degrades_and_coverage():
    agent = ProductResearchAgent(amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")))
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert run.status == "COMPLETED" and len(run.stages) == 9
    assert [s.stage for s in run.stages] == list(STAGES)
    degraded = {s.stage for s in run.stages if s.degraded}
    assert degraded == {"category", "supplier"}
    keyword = run.stage("keyword")
    # FR-009：未配置联想词爬虫时使用预设扩展词兜底，显式 Low 置信度（非实时数据）
    assert keyword.status == "ok" and keyword.confidence == "Low"
    assert keyword.data["fallback_used"] is True and keyword.data["keywords"]
    assert "预设扩展词兜底" in keyword.source
    review = run.stage("review")
    assert review.data["text_analysis_status"] == "degraded"
    assert review.data["review_text_status"] == "unavailable"
    score = run.stage("score").data
    assert score["covered_dimensions"] == 3 and score["total_dimensions"] == 5
    assert score["missing_dimensions"] == ["竞争", "供应链"]
    assert "未按 0 分计" in score["coverage_note"]
    assert "待补数据清单" in run.report_markdown
    assert "评论分析" in run.report_markdown and "缺评论文本" in run.report_markdown
    ev = {row["阶段"]: row["状态"] for row in run.evidence_table}
    assert ev["评论分析"] == "部分接入（文本洞察降级）"
    assert ev["关键词研究"] == "已完成（预设词兜底）"
    assert all(set(["来源", "证据", "置信度", "数据更新时间"]).issubset(row) for row in run.evidence_table)


def test_full_pipeline_with_all_sources_no_degradation_and_five_dimensions():
    amazon = FakeAmazon()
    trends = FakeTrends(_trend_payload("up"))
    product = FakeProduct()
    auto = FakeAutocomplete()
    supplier = FakeSupplier()
    agent = ProductResearchAgent(
        amazon_source=amazon, trends_source=trends, product_source=product,
        autocomplete_source=auto, supplier_source=supplier,
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert run.status == "COMPLETED"
    assert all(not s.degraded for s in run.stages), [(s.stage, s.missing_reason) for s in run.stages if s.degraded]
    assert run.stage("category").data["node_count"] == 4
    assert run.stage("review").data["text_analysis_status"] == "ok"
    assert run.stage("supplier").data["supplier_count"] == 3
    score = run.stage("score").data
    assert score["covered_dimensions"] == 5 and score["missing_dimensions"] == []
    assert score["total_score"] is not None and score["grade"] in {"A", "B", "C", "D"}
    assert product.calls == 2 and auto.calls == 1 and supplier.calls == 1

    # 第二次命中 6 小时缓存（market/trend/profit/category/keyword/supplier）
    run2 = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert product.calls == 2 and auto.calls == 1 and supplier.calls == 1 and amazon.calls == 1
    assert {"市场概览", "趋势分析", "利润测算", "关键词研究", "供应商寻源"}.issubset(set(run2.cache_hits))
    assert run2.stage("review").cached is True and run2.stage("competitor").cached is True


def test_keyword_fallback_preset_when_autocomplete_returns_empty():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete([], error="429"),
        supplier_source=FakeSupplier(),
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    kw = run.stage("keyword")
    # FR-009：联想词不可用 → 预设扩展词兜底（Low、非实时、显式标注，原诊断保留）
    assert kw.status == "ok" and kw.confidence == "Low"
    assert kw.data["fallback_used"] is True
    assert kw.data["keywords"] and kw.data["keywords"][0]["keyword"] == "pet water fountain"
    assert kw.data["keywords"][1]["keyword"] == "pet water fountain filter"
    assert "预设扩展词兜底" in kw.source and "非实时" in kw.data["fallback_note"]
    assert "429" in kw.data["source_diagnostic"] and "429" in kw.evidence.evidence


def test_trend_down_aborts_without_guessing_later_stages():
    agent = ProductResearchAgent(amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("down")))
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert run.status == "ABORTED" and "下行" in run.aborted_reason
    assert len(run.stages) == 9
    assert all(s.status == "skipped" for s in run.stages[2:])
    assert run.stage("score").data.get("total_score") is None


def test_profit_below_target_aborts_supplier_and_score():
    agent = ProductResearchAgent(amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")))
    run = agent.run(ResearchRequest(keyword="pet water fountain", price_usd="15.00", unit_cost_usd="12.00"))
    assert run.status == "ABORTED" and "利润率" in run.aborted_reason
    assert run.stage("supplier").status == "skipped"
    assert run.stage("score").status == "skipped"


def test_degraded_sources_still_complete_pipeline_with_low_confidence():
    amazon = FakeAmazon(products=[], error="HTTP 403: Forbidden")
    trends = FakeTrends(payload=None, error=RuntimeError("429 Too Many Requests"))
    agent = ProductResearchAgent(amazon_source=amazon, trends_source=trends)
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert run.status == "COMPLETED"
    assert all(s.degraded for s in run.stages[:2])
    assert run.stage("review").degraded is True
    assert "403" in run.stage("market_overview").missing_reason
    assert run.stage("trend").data["direction"] == "stable" and run.stage("trend").confidence == "Low"
    assert run.stage("score").data["covered_dimensions"] == 1


def test_cache_ttl_6h_cached_flag_and_refresh():
    amazon, trends = FakeAmazon(), FakeTrends(_trend_payload("up"))
    agent = ProductResearchAgent(amazon_source=amazon, trends_source=trends, cache_ttl_seconds=21600)
    r1 = agent.run(ResearchRequest(keyword="pet water fountain"))
    r2 = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert r1.cache_hits == () and len(r2.cache_hits) == 3
    assert r2.stage("market_overview").cached is True
    assert amazon.calls == 1 and trends.calls == 1
    r3 = agent.run(ResearchRequest(keyword="pet water fountain", refresh_cache=True))
    assert r3.cache_hits == () and amazon.calls == 2 and trends.calls == 2


@pytest.mark.parametrize(
    "scores,expected",
    [
        ({"demand": 90, "trend": 90, "competition": 90, "profit": 90, "supply": 90}, "A"),
        ({"demand": 70, "trend": 70, "competition": 70, "profit": 70, "supply": 70}, "B"),
        ({"demand": 50, "trend": 50, "competition": 50, "profit": 50, "supply": 50}, "C"),
        ({"demand": 20, "trend": 20, "competition": 20, "profit": 20, "supply": 20}, "D"),
    ],
)
def test_composite_score_grades(scores, expected):
    res = score_product(scores)
    assert res.data["grade"] == expected and res.data["covered_dimensions"] == 5


def test_degraded_stage_and_report_evidence():
    d = degraded_stage("review", "无评论数据源", empty_data={"pains": []})
    assert d.degraded and d.confidence == "Low" and d.evidence.confidence == "Low"
    report = build_research_report(keyword="k", marketplace="US", stages=[d])
    assert "来源" in report and "证据" in report and "数据更新时间" in report


def test_suggest_reference_params_from_market_and_1688_medians():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(), supplier_source=FakeSupplier()
    )
    ref = suggest_reference_params(agent, "pet water fountain", "US")
    # Amazon 样本价 29.99 / 39.50 → 中位数 34.745 四舍五入 34.75
    assert ref["price_usd"] == "34.75"
    assert ref["price_basis"]["sample_size"] == 2
    # 1688 样本 35.00 / 28.50 / 40.00 → 中位数 35.00 CNY ÷ 7.1 = 4.9296 → 4.93
    assert ref["unit_cost_usd"] == "4.93"
    assert ref["cost_basis"]["median_cny"] == "35.00"
    assert ref["cost_basis"]["fx_cny_per_usd"] == "7.1"
    assert ref["warnings"] == []


def test_suggest_reference_params_returns_none_without_data():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(products=[], error="403 captcha"),
        trends_source=FakeTrends(),
        supplier_source=FakeSupplier(offers=[]),
    )
    ref = suggest_reference_params(agent, "unknown niche", "US")
    assert ref["price_usd"] is None and ref["unit_cost_usd"] is None
    assert ref["price_basis"] is None and ref["cost_basis"] is None
    assert any("Amazon" in w for w in ref["warnings"])
    assert any("1688" in w for w in ref["warnings"])


def test_parse_price_handles_double_dot_and_crawler_offscreen_price():
    assert parse_price("$76..49") == Decimal("76.49")
    assert parse_price("$1,299..00") == Decimal("1299.00")
    html = """
    <div data-component-type="s-search-result" data-asin="B0PRICE001">
      <h2><a href="/dp/B0PRICE001"><span>Phone Case Test</span></a></h2>
      <span class="a-price"><span class="a-offscreen">$76.49</span>
        <span class="a-price-symbol">$</span><span class="a-price-whole">76.</span><span class="a-price-fraction">49</span>
      </span>
    </div>
    <div data-component-type="s-search-result" data-asin="B0PRICE002">
      <h2><a href="/dp/B0PRICE002"><span>Phone Case No Offscreen</span></a></h2>
      <span class="a-price"><span class="a-price-symbol">$</span>
        <span class="a-price-whole">25.</span><span class="a-price-fraction">99</span>
      </span>
    </div>
    """
    rows = AmazonSearchCrawler()._parse_search_html(html, "US")
    assert [r["价格"] for r in rows] == ["$76.49", "$25.99"]
    assert parse_price(rows[0]["价格"]) == Decimal("76.49")


def test_search_retries_once_when_page_has_no_cards_then_reports_error(monkeypatch):
    crawler = AmazonSearchCrawler()
    calls = {"n": 0}

    def fake_request_text(url):
        calls["n"] += 1
        crawler.last_status = 200
        crawler.last_response_bytes = 2336
        return "<html><body></body></html>"

    monkeypatch.setattr(crawler, "request_text", fake_request_text)
    monkeypatch.setattr(crawler, "_delay", lambda: None)
    assert crawler.search("huawei phones", "US", 10) == []
    assert calls["n"] == 2
    assert "未解析到商品卡片" in crawler.last_error


def test_generic_accessory_filter_for_phones_but_keeps_accessory_queries():
    assert _is_generic_accessory_title("适用华为手机壳防摔保护套") is True
    assert _is_generic_accessory_title("Huawei Phone Case Shockproof Cover") is True
    assert _is_generic_accessory_title("华为手机 5G 智能手机 全网通") is False
    assert _query_is_accessory("huawei phones") is False
    assert _query_is_accessory("phone case") is True
    assert _query_is_accessory("pet water fountain filter") is True


def test_suggest_reference_params_warns_when_cost_far_below_price():
    class CheapAccessorySupplier(FakeSupplier):
        def search(self, keyword, max_results=20):
            return [
                {"product_title": "华为手机壳", "price": "4.30", "min_order_qty": 2, "link": "l1"},
                {"product_title": "华为手机壳2", "price": "4.30", "min_order_qty": 2, "link": "l2"},
                {"product_title": "华为手机壳3", "price": "4.30", "min_order_qty": 2, "link": "l3"},
            ]

    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(), supplier_source=CheapAccessorySupplier()
    )
    ref = suggest_reference_params(agent, "huawei phones", "US")
    assert ref["unit_cost_usd"] == "0.61"
    assert any("可能匹配到配件/耗材" in w for w in ref["warnings"])
    assert ref["cost_basis"]["sample_titles"]


def test_review_lexicon_supports_non_pet_categories():
    products = AmazonSearchCrawler()._parse_search_html(SAMPLE_HTML, "US")
    details = {
        "B0PET001": {
            "title": "Smart Phone 5G 128GB", "rating": "4.4", "review_count": 500,
            "histogram": {"5": "70", "4": "15", "3": "5", "2": "4", "1": "6"},
            "customers_say": "Customers like the fast performance and good battery life. Some report it gets hot and battery drains quickly.",
        }
    }
    res = analyze_reviews(products, details=details)
    assert res.data["text_analysis_status"] == "ok"
    pros = {p["label"] for p in res.data["pros"]}
    pains = {p["label"] for p in res.data["pains"]}
    assert "性能流畅" in pros and "电池续航好" in pros
    assert "过热" in pains and "电池/续航问题" in pains
    assert res.data["improvements"]


def test_report_includes_assumptions_and_chinese_action_label():
    agent = ProductResearchAgent(amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")))
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    score = run.stage("score").data
    assert score["action_label"] in {"建议进入", "谨慎评估", "建议放弃"}
    assert "## 关键假设（利润测算）" in run.report_markdown
    assert "售价 $29.99" in run.report_markdown and "目标利润率 25" in run.report_markdown


def test_suggest_reference_params_reuses_agent_cache():
    amazon, supplier = FakeAmazon(), FakeSupplier()
    agent = ProductResearchAgent(
        amazon_source=amazon, trends_source=FakeTrends(), supplier_source=supplier
    )
    r1 = suggest_reference_params(agent, "pet water fountain", "US", search_limit=20, supplier_max_results=20)
    r2 = suggest_reference_params(agent, "pet water fountain", "US", search_limit=20, supplier_max_results=20)
    assert r1["price_usd"] == r2["price_usd"] == "34.75"
    assert r1["unit_cost_usd"] == r2["unit_cost_usd"] == "4.93"
    assert amazon.calls == 1 and supplier.calls == 1


def test_progress_events_emit_running_and_final_states():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    events = []
    run = agent.run(ResearchRequest(keyword="pet water fountain"), on_event=events.append)
    assert run.status == "COMPLETED"
    per_stage = {}
    for ev in events:
        per_stage.setdefault(ev["stage"], []).append(ev["state"])
    assert list(per_stage) == list(STAGES)
    for stage in STAGES:
        assert per_stage[stage][0] == "running"
        assert per_stage[stage][-1] == "ok"

    # 趋势下行提前终止：后续阶段事件为 skipped
    down_events = []
    down = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("down"))
    )
    run2 = down.run(ResearchRequest(keyword="pet water fountain"), on_event=down_events.append)
    assert run2.status == "ABORTED"
    last = {ev["stage"]: ev["state"] for ev in down_events}
    assert last["market_overview"] == "ok" and last["trend"] == "ok"
    assert all(last[s] == "skipped" for s in STAGES[2:])

    # 回调异常不影响调研结果
    def _boom(_event):
        raise RuntimeError("ui crashed")

    run3 = agent.run(ResearchRequest(keyword="pet water fountain", refresh_cache=True), on_event=_boom)
    assert run3.status == "COMPLETED"


def test_report_generation_failure_falls_back_to_json_summary(monkeypatch):
    import src.agents.product_research as pr_module

    def _break_report(**_kwargs):
        raise RuntimeError("report template error")

    monkeypatch.setattr(pr_module, "build_research_report", _break_report)
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert "报告生成失败" in run.report_markdown
    assert "```json" in run.report_markdown and "market_overview" in run.report_markdown
    assert "report template error" in run.report_markdown
    assert run.status == "COMPLETED" and len(run.stages) == 9


def test_run_tool_unknown_intent_returns_none_and_single_market_uses_cache():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    req = ResearchRequest(keyword="pet water fountain")
    assert agent.run_tool("nonexistent_tool", req) is None
    first = agent.run_tool("market_overview", req)
    assert first.stage == "market_overview" and first.status == "ok" and first.cached is False
    assert agent.amazon.calls == 1
    again = agent.run_tool("market_overview", req)
    assert again.cached is True and agent.amazon.calls == 1
    # 单个工具失败时返回显式降级阶段而非抛异常
    empty = ProductResearchAgent(amazon_source=FakeAmazon(products=[], error="403"), trends_source=FakeTrends(None))
    degraded = empty.run_tool("competitor", req)
    assert degraded.degraded is True and degraded.confidence == "Low"


# ------------------------------------------------- 选品功能重建补充测试（评论/供应商/评分理由/报告/流式）
def test_analyze_reviews_uses_actual_public_reviews_when_available():
    res = analyze_reviews([], collected_reviews=sample_actual_reviews(), review_fetch_attempted=True)
    assert res.status == "ok" and res.degraded is False
    data = res.data
    assert data["review_text_status"] == "ok" and data["review_fetch_attempted"] is True
    assert data["collected_review_count"] == 5
    assert data["review_samples"] == 5
    assert data["avg_rating"] == "3.60"  # (5+4+1+5+3)/5
    assert data["sentiment"] == {"positive": "60.00", "neutral": "20.00", "negative": "20.00"}
    assert data["rating_distribution"]["5星"] == "40.00"
    assert "实际抓取" in data["text_analysis_basis"]
    labels_pro = {p["label"] for p in data["pros"]}
    labels_pain = {p["label"] for p in data["pains"]}
    assert "运行安静" in labels_pro and "易于清洁" in labels_pro
    assert "水泵/电机故障" in labels_pain and "漏水/渗水" in labels_pain
    assert any("水泵/电机故障" in s and "实际评论" in s for s in data["improvements"])
    assert res.confidence == "Medium"


def test_agent_review_fetch_blocked_falls_back_with_explicit_note():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
        reviews_source=FakeReviews(error="公开评论页被重定向到登录/风控页，未尝试绕过"),
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    review = run.stage("review")
    assert review.data["review_fetch_attempted"] is True
    assert review.data["review_text_status"] == "blocked"
    assert "登录/风控" in review.data["review_fetch_note"]
    assert review.data["collected_review_count"] == 0
    assert "Customers say 摘要" in review.data["text_analysis_basis"]
    assert "逐条评论未取得" in review.evidence.evidence


def test_agent_review_fetch_success_uses_text_and_caches():
    reviews = FakeReviews(payloads={
        "B0PET001": sample_actual_reviews()[:3],
        "B0PET002": sample_actual_reviews()[3:],
    })
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(), reviews_source=reviews,
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    review = run.stage("review")
    assert review.data["review_text_status"] == "ok"
    assert review.data["collected_review_count"] == 5
    assert "实际抓取" in review.data["text_analysis_basis"]
    assert reviews.calls == 2
    run2 = agent.run(ResearchRequest(keyword="pet water fountain"))
    assert run2.stage("review").cached is True
    assert reviews.calls == 2  # 6 小时缓存命中，不重复抓取


def test_supplier_marks_alibaba_not_integrated_and_empty_after_filter():
    rows = sample_1688_offers()
    res = analyze_suppliers(rows, keyword="pet water fountain")
    assert res.data["platforms"] == ["1688"]
    assert res.data["unavailable_platforms"][0]["platform"] == "Alibaba"
    assert "Alibaba" in res.data["field_gaps"] and "Alibaba" in res.evidence.evidence
    empty = analyze_suppliers(rows, keyword="x", max_price_cny="1")
    assert empty.status == "ok" and empty.data["supplier_count"] == 0
    assert "无符合条件" in empty.data["empty_after_filter_note"]


def test_score_stage_lists_dimension_reasons_and_report_has_all_sections():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    score = run.stage("score").data
    reasons = score["dimension_reasons"]
    assert set(reasons) == {"demand", "trend", "competition", "profit", "supply"}
    assert all(reasons.values())
    assert "评论数中位数" in reasons["demand"]
    assert "方向 up" in reasons["trend"]
    assert "Top3 品牌集中度" in reasons["competition"]
    assert "利润率" in reasons["profit"]
    assert "1688 候选 3 家" in reasons["supply"]
    assert score["decision_summary"].startswith("综合总分")

    md = run.report_markdown
    for heading in (
        "## 执行摘要", "## 市场概览", "## 趋势分析", "## 类目穿透", "## 竞品分析", "## 评论洞察",
        "## 关键词策略", "## 利润测算", "## 供应商信息", "## 综合评分与建议", "## 结论与证据表",
        "## 关键假设（利润测算）", "## 下一步行动建议",
    ):
        assert heading in md, heading
    assert "评分理由" in md and "首批资金占用估算" in md
    assert "Alibaba 平台本期未接入" in md
    assert "维度得分理由" in run.stage("score").evidence.evidence


def test_stream_run_yields_stage_events_then_result():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    events = list(agent.stream_run(ResearchRequest(keyword="pet water fountain")))
    stage_events = [e for e in events if e["type"] == "stage"]
    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 1 and results[0]["run"].status == "COMPLETED"
    assert {e["stage"] for e in stage_events} == set(STAGES)
    first_states = {}
    for e in stage_events:
        first_states.setdefault(e["stage"], e["state"])
    assert first_states["market_overview"] == "running"
    assert events[-1]["type"] == "result"


# ------------------------------------------------- ERP customer-voice 评论与 supplier-quotes 报价
def test_analyze_reviews_marks_erp_customer_voice_source_and_keeps_metadata():
    reviews = [{
        "asin": "SO-1", "sku": "SKT-OL-L", "platform": "Amazon", "store_name": "MIMI Apparel US",
        "rating": 5, "title": "很好", "text": "Very quiet and easy to clean.",
        "date": "2026-09-16", "verified": None, "helpful": None,
    }]
    res = analyze_reviews(
        [], collected_reviews=reviews, review_fetch_note="ERP customer-voice 匹配评论 1 条",
        review_fetch_attempted=True,
        collected_review_source="ERP 商品评论（customer-voice，逐条评论）",
    )
    data = res.data
    assert data["review_text_status"] == "ok" and data["collected_review_count"] == 1
    assert data["review_source"] == "ERP 商品评论（customer-voice，逐条评论）"
    assert "ERP 商品评论" in data["text_analysis_basis"]
    assert data["collected_reviews"][0]["sku"] == "SKT-OL-L"
    assert data["collected_reviews"][0]["platform"] == "Amazon"
    assert "ERP 商品评论" in res.evidence.source
    assert res.confidence == "Low"  # 1 条 < 5 条


def test_analyze_suppliers_merges_erp_quotes_and_filters_currency_aware():
    erp_quotes = [
        {"quote_no": "Q-CNY-1", "supplier_code": "S1", "supplier_name": "甲", "sku": "SKU-A",
         "product_name": "针织半身裙", "currency": "CNY", "unit_price": "35.00", "minimum_quantity": 100,
         "minimum_amount": "3500.00", "lead_days": 6, "valid_from": "2026-01-01", "valid_to": "2026-12-31",
         "enabled": True, "version": 2, "status": "effective"},
        {"quote_no": "Q-CNY-HIGH", "supplier_code": "S2", "supplier_name": "乙", "sku": "SKU-A",
         "currency": "CNY", "unit_price": "80.00", "minimum_quantity": 50, "enabled": True, "version": 1},
        {"quote_no": "Q-USD-1", "supplier_code": "S3", "supplier_name": "丙", "sku": "SKU-A",
         "currency": "USD", "unit_price": "6.00", "minimum_quantity": 200, "enabled": True, "version": 1},
    ]
    res = analyze_suppliers(
        [], keyword="针织半身裙", max_price_cny="50", max_moq=250,
        erp_quotes=erp_quotes, erp_quote_note="ERP supplier-quotes 匹配报价 3 条",
    )
    assert res.status == "ok" and res.degraded is False
    data = res.data
    assert data["supplier_count"] == 0 and data["erp_quote_count"] == 2
    assert data["erp_quote_filtered_out"] == 1  # CNY 80 > 50 被筛除
    assert {q["quote_no"] for q in data["erp_quotes"]} == {"Q-CNY-1", "Q-USD-1"}
    assert data["erp_quotes"][0]["quote_no"] == "Q-CNY-1"  # CNY 优先
    assert data["erp_quotes"][0]["lead_days"] == 6 and data["erp_quotes"][0]["minimum_amount"] == "3500.00"
    assert "USD" in data["currency_note"] and "不按汇率换算" not in data["note"]
    assert "ERP supplier-quotes" in res.source and "Alibaba" in res.evidence.evidence
    assert "ERP supplier-quotes" in data["note"] or "ERP 已登记" in data["note"]


def test_agent_uses_erp_reviews_and_erp_quotes_before_fallbacks():
    class FakeErpData:
        last_error = None
        last_review_meta = {"matched_skus": ["SKT-OL-L"], "scanned": 20, "total": 20, "truncated": False}
        last_quote_meta = {"skus_queried": ["SKT-OL-L"], "skus_truncated": False}

        def __init__(self):
            self.review_calls = 0
            self.quote_calls = 0

        def fetch_reviews(self, keyword, marketplace="US", max_reviews=5):
            self.review_calls += 1
            return {
                "reviews": [{
                    "asin": "SO-1", "sku": "SKT-OL-L", "platform": "Amazon",
                    "rating": 5, "title": "Great", "text": "Very quiet and easy to clean.",
                    "date": "2026-09-16", "verified": None, "helpful": None,
                }],
                "matched_skus": ["SKT-OL-L"], "scanned": 20, "total": 20, "truncated": False,
            }

        def fetch_supplier_quotes(self, keyword, max_quotes=20):
            self.quote_calls += 1
            return [{
                "quote_no": "Q-1", "supplier_code": "S1", "supplier_name": "甲", "sku": "SKT-OL-L",
                "product_name": "针织半身裙", "currency": "CNY", "unit_price": "35.00",
                "minimum_quantity": 100, "minimum_amount": "3500.00", "lead_days": 6,
                "valid_from": "2026-01-01", "valid_to": "2026-12-31", "enabled": True,
                "version": 2, "status": "effective",
            }]

    erp = FakeErpData()
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(), reviews_source=FakeReviews(error="公开评论页被拦截"),
        erp_data=erp,
    )
    run = agent.run(ResearchRequest(keyword="针织半身裙"))
    review = run.stage("review")
    assert review.data["review_text_status"] == "ok"
    assert "ERP 商品评论" in review.data["review_source"]
    assert "ERP customer-voice 匹配评论 1 条" in (review.data["review_fetch_note"] or "")
    assert review.data["collected_reviews"][0]["sku"] == "SKT-OL-L"
    supplier = run.stage("supplier")
    assert supplier.data["erp_quote_count"] == 1
    assert supplier.data["erp_quote_note"].startswith("ERP supplier-quotes 匹配报价 1 条")
    assert "supplier-quotes" in supplier.source
    assert "ERP 已登记报价" in run.report_markdown
    supplier_row = next(row for row in run.evidence_table if row["阶段"] == "供应商寻源")
    assert "ERP supplier-quotes 报价 1 条" in supplier_row["证据"]

    # 6 小时缓存：第二次运行不重复请求 ERP 评论/报价
    run2 = agent.run(ResearchRequest(keyword="针织半身裙"))
    assert run2.stage("review").cached is True
    assert erp.review_calls == 1 and erp.quote_calls == 1


def test_agent_erp_review_no_match_falls_back_and_records_both_reasons():
    class NoMatchErp:
        last_error = "ERP 商品主数据未匹配到关键词「pet water fountain」"
        last_review_meta = {}
        last_quote_meta = {}

        def fetch_reviews(self, keyword, marketplace="US", max_reviews=5):
            return None

        def fetch_supplier_quotes(self, keyword, max_quotes=20):
            return None

    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
        reviews_source=FakeReviews(error="公开评论页被重定向到登录/风控页，未尝试绕过"),
        erp_data=NoMatchErp(),
    )
    run = agent.run(ResearchRequest(keyword="pet water fountain"))
    review = run.stage("review")
    assert review.data["review_text_status"] == "blocked"
    note = review.data["review_fetch_note"] or ""
    assert "ERP customer-voice" in note and "登录/风控" in note
    supplier = run.stage("supplier")
    assert supplier.status == "ok" and supplier.data["supplier_count"] == 3
    assert supplier.data["erp_quote_count"] == 0
    assert "ERP supplier-quotes" in (supplier.data.get("erp_quote_error") or "")


def test_agent_supplier_stage_ok_with_only_erp_quotes_when_1688_empty():
    class QuoteOnlyErp:
        last_error = None
        last_review_meta = {}
        last_quote_meta = {"skus_queried": ["SKU-A"], "skus_truncated": False}

        def fetch_reviews(self, keyword, marketplace="US", max_reviews=5):
            return None

        def fetch_supplier_quotes(self, keyword, max_quotes=20):
            return [{
                "quote_no": "Q-9", "supplier_code": "S9", "supplier_name": "甲", "sku": "SKU-A",
                "currency": "CNY", "unit_price": "39.00", "minimum_quantity": 24, "lead_days": 7,
                "enabled": True, "version": 1, "status": "effective",
            }]

    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(), trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(), autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(offers=[], error="1688 风控"),
        erp_data=QuoteOnlyErp(),
    )
    stage = agent.run_tool("supplier", ResearchRequest(keyword="针织半身裙"))
    assert stage is not None and stage.status == "ok" and stage.degraded is False
    assert stage.data["supplier_count"] == 0 and stage.data["erp_quote_count"] == 1
    assert "1688 频道页未返回" in stage.data["note"]


def test_score_coverage_limited_caps_grade_and_notes():
    """覆盖权重不足 50% 时等级封顶 C（避免仅 1/5 维度利润高分仍显示 A 级强烈推荐）。"""
    res = score_product({"profit": 90})
    d = res.data
    assert d["total_score"] == "90.00"
    assert d["raw_grade"] == "A" and d["grade"] == "C" and d["action"] == "caution"
    assert d["coverage_limited"] is True and d["coverage_weight_pct"] == "20.00"
    assert "封顶" in d["rating_note"] and "复评" in d["rating_note"]
    assert "封顶" in res.evidence.evidence
    assert d["grade_label"] == "谨慎"

    # 利润(20%) + 需求(30%) = 50% 已达阈值 → 不封顶
    two = score_product({"profit": 90, "demand": 90}).data
    assert two["coverage_weight_pct"] == "50.00" and two["coverage_limited"] is False
    assert two["grade"] == "A" and two["action"] == "go"

    # 原本就是 C/D 的不改等级，只附限制说明
    low = score_product({"profit": 40}).data
    assert low["grade"] == "D" and low["action"] == "abandon"
    assert low["coverage_limited"] is True and "封顶" not in low["rating_note"]


def test_report_and_evaluate_dimensions_include_coverage_limit_note():
    from src.rules.product_research import build_score_stage

    probe = degraded_stage("profit", "缺数据")
    evaluated = build_score_stage(
        {"profit": 90}, market=probe, trend=probe, competitor=probe, profit=probe, supplier=probe,
    )
    d = evaluated.data
    assert d["grade"] == "C" and d["coverage_limited"] is True
    assert "封顶" in d["decision_summary"]

    report = build_research_report(keyword="小米手机", marketplace="UK", stages=[evaluated])
    assert "评分限制" in report and "封顶" in report and "C 级 · 谨慎" in report
