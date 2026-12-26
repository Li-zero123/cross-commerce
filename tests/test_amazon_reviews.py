"""Amazon 公开评论页爬虫解析与拦截识别（离线夹具，不访问外网）。"""
from src.adapters.amazon_reviews import AmazonReviewsCrawler, _looks_blocked, parse_reviews_html

REVIEWS_HTML = """
<html><body>
<div id="customer_review-R1" data-hook="review">
  <div class="a-profile-name">Alice</div>
  <i data-hook="review-star-rating"><span class="a-icon-alt">5.0 out of 5 stars</span></i>
  <a data-hook="review-title"><span>5.0 out of 5 stars</span><span>Super quiet fountain</span></a>
  <span data-hook="review-body"><span>Very quiet pump and easy to clean. My cats love it.</span></span>
  <span data-hook="review-date">Reviewed in the United States on November 1, 2026</span>
  <span data-hook="avp-badge">Verified Purchase</span>
  <span data-hook="helpful-vote-statement">3 people found this helpful</span>
</div>
<div id="customer_review-R2" data-hook="review">
  <i data-hook="review-star-rating"><span class="a-icon-alt">1.0 out of 5 stars</span></i>
  <a data-hook="review-title"><span>1.0 out of 5 stars</span><span>Pump stopped working</span></a>
  <span data-hook="review-body"><span>The pump stopped working after two weeks and started leaking.</span></span>
  <span data-hook="review-date">Reviewed in the United States on October 2, 2026</span>
</div>
<div data-hook="review"><span data-hook="review-body"><span>Duplicate without id</span></span></div>
</body></html>
"""


def test_parse_reviews_html_extracts_review_fields():
    rows = parse_reviews_html(REVIEWS_HTML, asin="B0PET001")
    assert len(rows) == 3
    first = rows[0]
    assert first["id"] == "customer_review-R1" and first["asin"] == "B0PET001"
    assert first["rating"] == "5.0"
    assert first["title"] == "Super quiet fountain"
    assert "quiet pump" in first["text"]
    assert first["date"].endswith("November 1, 2026")
    assert first["verified"] is True and first["author"] == "Alice"
    assert first["helpful"] == "3 people found this helpful"
    second = rows[1]
    assert second["rating"] == "1.0" and second["verified"] is False and second["helpful"] is None
    assert "stopped working" in second["text"]


def test_parser_ignores_empty_review_blocks_and_handles_no_reviews():
    assert parse_reviews_html("<html><body>No reviews yet</body></html>") == []
    assert parse_reviews_html(
        '<div data-hook="review"><i><span class="a-icon-alt">4.0 out of 5 stars</span></i></div>'
    ) == []


def test_blocked_detection_for_login_captcha_and_guard_pages():
    assert "登录/风控" in _looks_blocked("<html>ok</html>", "https://www.amazon.com/ap/signin?x=1")
    assert "登录/风控" in _looks_blocked("<html>ok</html>", "https://www.amazon.com/edgex/guard/rx?x=1")
    assert "验证码" in _looks_blocked("<html>Enter the characters you see below</html>", "https://www.amazon.com/product-reviews/x")
    assert _looks_blocked("<html>normal page</html>", "https://www.amazon.com/product-reviews/B0PET001/") is None


def test_crawler_fetch_blocked_returns_none_with_reason_and_never_bypasses():
    crawler = AmazonReviewsCrawler()
    crawler.request_text = lambda url: "<html><body>robot check</body></html>"  # type: ignore[method-assign]
    crawler.last_final_url = "https://www.amazon.com/product-reviews/B0PET001/"
    assert crawler.fetch("B0PET001", "US", 5) is None
    assert "验证码/风控" in crawler.last_error and "未尝试绕过" in crawler.last_error


def test_crawler_fetch_login_redirect_returns_none():
    crawler = AmazonReviewsCrawler()
    crawler.request_text = lambda url: "<html><body>Sign in</body></html>"  # type: ignore[method-assign]
    crawler.last_final_url = "https://www.amazon.com/ap/signin?openid=x"
    assert crawler.fetch("B0PET001", "US", 5) is None
    assert "登录/风控页" in crawler.last_error


def test_crawler_fetch_success_respects_max_reviews_and_validates_asin():
    crawler = AmazonReviewsCrawler()
    crawler.request_text = lambda url: REVIEWS_HTML  # type: ignore[method-assign]
    crawler.last_final_url = "https://www.amazon.com/product-reviews/B0PET001/"
    payload = crawler.fetch("B0PET001", "US", 2)
    assert payload is not None and payload["asin"] == "B0PET001"
    assert payload["parsed_count"] == 2 and len(payload["reviews"]) == 2
    assert crawler.fetch("bad-asin", "US", 5) is None
    assert "ASIN 格式无效" in crawler.last_error
    assert crawler.fetch("B0PET001", "US", 0) is None


def test_crawler_fetch_no_review_blocks_sets_error():
    crawler = AmazonReviewsCrawler()
    crawler.request_text = lambda url: "<html><body>Your search did not match any reviews</body></html>"  # type: ignore[method-assign]
    crawler.last_final_url = "https://www.amazon.com/product-reviews/B0PET001/"
    assert crawler.fetch("B0PET001", "US", 5) is None
    assert "未解析到逐条评论" in crawler.last_error
