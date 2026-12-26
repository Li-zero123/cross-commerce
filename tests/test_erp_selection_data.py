"""ERP 选品只读数据适配器测试（customer-voice 评论 / supplier-quotes 报价）。"""
from src.adapters.erp_selection_data import ErpSelectionData


class FakeSelectionErp:
    def __init__(self, *, products=None, voice_pages=None, quotes=None, fail=None):
        self.products = products or []
        self.voice_pages = voice_pages or {}
        self.quotes = quotes or {}
        self.fail = set(fail or ())
        self.calls = []

    def query_raw(self, key, params=None):
        p = dict(params or {})
        self.calls.append((key, p))
        if key in self.fail:
            raise RuntimeError(f"{key} down")
        if key == "products":
            q = str(p.get("q") or "").lower()
            rows = [r for r in self.products if q in str(r.get("name") or "").lower() or q in str(r.get("sku") or "").lower()]
            return {"items": rows[: int(p.get("limit") or 50)], "total": len(rows)}
        if key == "customer_voice":
            off = int(p.get("offset") or 0)
            lim = int(p.get("limit") or 100)
            items = self.voice_pages.get("items", [])
            return {"items": items[off:off + lim], "total": len(items)}
        if key == "supplier_quotes":
            sku = str(p.get("sku") or "")
            rows = [r for r in self.quotes.get(sku, [])]
            return {"items": rows, "total": len(rows)}
        raise AssertionError(f"unexpected key {key}")


def _voice(rid, sku, rating=5, title="Great", body="Very quiet and easy to clean.", platform="Amazon"):
    return {
        "id": rid, "sku": sku, "related_no": f"SO-{rid}", "rating": rating, "title": title,
        "body": body, "business_date": "2026-09-16", "platform": platform,
        "store_name": "MIMI Apparel US", "visibility": "visible",
    }


def test_fetch_reviews_matches_products_and_filters_by_sku():
    erp = FakeSelectionErp(
        products=[{"sku": "SKT-OL-L", "name": "针织半身裙 橄榄绿 L"}, {"sku": "SKT-BK-M", "name": "针织半身裙 黑色 M"}],
        voice_pages={"items": [
            _voice(1, "OTHER-1", body="noise"),
            _voice(2, "SKT-OL-L", body="Very quiet pump and easy to clean."),
            _voice(3, "SKT-BK-M", rating=1, title="Pump broke", body="The pump stopped working and started leaking."),
        ]},
    )
    data = ErpSelectionData(erp).fetch_reviews("针织半身裙", "US", max_reviews=5)
    assert data is not None
    reviews = data["reviews"]
    assert len(reviews) == 2
    assert reviews[0]["asin"] == "SO-2" and reviews[0]["sku"] == "SKT-OL-L"
    assert reviews[0]["platform"] == "Amazon" and reviews[0]["verified"] is None
    assert reviews[0]["text"] == "Very quiet pump and easy to clean."
    assert data["matched_skus"] == ["SKT-OL-L", "SKT-BK-M"]
    assert data["scanned"] == 3 and data["total"] == 3 and data["truncated"] is False


def test_fetch_reviews_no_product_match_sets_error_without_voice_scan():
    erp = FakeSelectionErp(products=[{"sku": "A", "name": "针织半身裙"}], voice_pages={"items": []})
    data = ErpSelectionData(erp).fetch_reviews("pet water fountain", "US", max_reviews=5)
    assert data is None
    adapter_keys = [k for k, _ in erp.calls]
    assert adapter_keys == ["products"]  # 不发起评论扫描
    # 直接调用实例检查 last_error（fetch_reviews 在实例上调用，这里重新构造以便断言）
    adapter = ErpSelectionData(erp)
    assert adapter.fetch_reviews("pet water fountain", "US", 5) is None
    assert "未匹配到关键词" in (adapter.last_error or "")


def test_fetch_reviews_reports_scanned_without_match_and_truncation():
    erp = FakeSelectionErp(
        products=[{"sku": "SKU-A", "name": "针织半身裙"}],
        voice_pages={"items": [_voice(i, "OTHER") for i in range(150)]},
    )
    adapter = ErpSelectionData(erp, review_max_pages=1)
    assert adapter.fetch_reviews("针织半身裙", "US", max_reviews=5) is None
    assert adapter.last_review_meta["scanned"] == 100 and adapter.last_review_meta["total"] == 150
    assert adapter.last_review_meta["truncated"] is True
    assert "已扫描 100/150" in (adapter.last_error or "") and "截断" in (adapter.last_error or "")


def test_fetch_reviews_respects_max_reviews_within_page():
    erp = FakeSelectionErp(
        products=[{"sku": "SKU-A", "name": "针织半身裙"}],
        voice_pages={"items": [_voice(i, "SKU-A") for i in range(10)]},
    )
    data = ErpSelectionData(erp).fetch_reviews("针织半身裙", "US", max_reviews=3)
    assert len(data["reviews"]) == 3


def test_fetch_supplier_quotes_maps_fields_dedupes_versions_and_sorts():
    erp = FakeSelectionErp(
        products=[{"sku": "SKU-A", "name": "针织半身裙 A"}],
        quotes={"SKU-A": [
            {"id": 1, "quote_no": "Q-1", "supplier_code": "S1", "supplier_name": "甲", "sku": "SKU-A",
             "product_name": "针织半身裙 A", "currency": "CNY", "unit_price": "38.00", "minimum_quantity": 100,
             "minimum_amount": "3800.00", "lead_days": 7, "valid_from": "2026-01-01", "valid_to": "2026-12-31",
             "enabled": True, "version": 1, "status": "effective"},
            {"id": 2, "quote_no": "Q-1", "supplier_code": "S1", "supplier_name": "甲", "sku": "SKU-A",
             "product_name": "针织半身裙 A", "currency": "CNY", "unit_price": "35.00", "minimum_quantity": 100,
             "minimum_amount": "3500.00", "lead_days": 6, "valid_from": "2026-01-01", "valid_to": "2026-12-31",
             "enabled": True, "version": 2, "status": "effective"},
            {"id": 3, "quote_no": "Q-2", "supplier_code": "S2", "supplier_name": "乙", "sku": "SKU-A",
             "product_name": "针织半身裙 A", "currency": "USD", "unit_price": "5.00", "minimum_quantity": 200,
             "minimum_amount": "1000.00", "lead_days": 12, "valid_from": "2026-01-01", "valid_to": "2026-12-31",
             "enabled": True, "version": 1, "status": "effective"},
        ]},
    )
    adapter = ErpSelectionData(erp)
    rows = adapter.fetch_supplier_quotes("针织半身裙", max_quotes=20)
    assert rows is not None and len(rows) == 2  # 同 quote_no 仅保留最高版本
    q1 = next(r for r in rows if r["quote_no"] == "Q-1")
    assert q1["version"] == 2 and q1["unit_price"] == "35.00"
    assert q1["lead_days"] == 6 and q1["minimum_quantity"] == 100
    assert q1["valid_from"] == "2026-01-01" and q1["status"] == "effective"
    assert rows[0]["quote_no"] == "Q-1"  # CNY 35 < USD 5? 排序按数值升序会 USD 5 在前？
    assert adapter.last_quote_meta["skus_queried"] == ["SKU-A"]


def test_fetch_supplier_quotes_no_match_and_errors():
    erp = FakeSelectionErp(products=[{"sku": "SKU-A", "name": "针织半身裙"}], quotes={})
    adapter = ErpSelectionData(erp)
    assert adapter.fetch_supplier_quotes("针织半身裙") is None
    assert "未查到 SKU" in (adapter.last_error or "")

    failed = FakeSelectionErp(products=[{"sku": "SKU-A", "name": "针织半身裙"}], fail={"products"})
    adapter2 = ErpSelectionData(failed)
    assert adapter2.fetch_supplier_quotes("针织半身裙") is None
    assert "ERP products 查询失败" in (adapter2.last_error or "")
    assert adapter2.fetch_reviews("针织半身裙") is None
    assert "ERP products 查询失败" in (adapter2.last_error or "")
