import pytest

from src.adapters.erp_adapter import ERPAdapter
from src.adapters.erp_contracts import get_contract
from src.domain.errors import ERPValidationError
from src.domain.models import ERPPage
from src.repositories.snapshot import TTLCache
from tests.fakes import Clock


class StubClient:
    def __init__(self, pages: list[ERPPage] | None = None) -> None:
        self._pages = list(pages or [])
        self.page_calls: list[tuple[str, dict]] = []
        self.raw_calls: list[tuple[str, dict]] = []

    def get_page(self, contract_key: str, params=None) -> ERPPage:
        self.page_calls.append((contract_key, dict(params or {})))
        if self._pages:
            return self._pages.pop(0)
        return ERPPage(contract_key, [{"id": len(self.page_calls)}], None, 1, len(self.page_calls) - 1)

    def get_raw(self, contract_key: str, params=None) -> dict:
        self.raw_calls.append((contract_key, dict(params or {})))
        contract = get_contract(contract_key)
        if contract.paginated:
            return {"items": [{"id": contract.index}], "total": 1, "limit": 1, "offset": 0}
        return {"ok": True, "index": contract.index}


def test_iter_items_walks_all_pages_and_stops_at_total():
    pages = [
        ERPPage("stock_transfers", [{"id": 1}, {"id": 2}], 5, 2, 0),
        ERPPage("stock_transfers", [{"id": 3}, {"id": 4}], 5, 2, 2),
        ERPPage("stock_transfers", [{"id": 5}], 5, 2, 4),
    ]
    stub = StubClient(pages)
    adapter = ERPAdapter(stub)
    ids = [item["id"] for item in adapter.iter_items("stock_transfers", page_size=2)]
    assert ids == [1, 2, 3, 4, 5]
    assert [params for _, params in stub.page_calls] == [
        {"limit": 2, "offset": 0},
        {"limit": 2, "offset": 2},
        {"limit": 2, "offset": 4},
    ]


def test_iter_items_stops_immediately_when_fetched_reaches_total():
    pages = [ERPPage("stock_transfers", [{"id": 1}, {"id": 2}], 2, 2, 0)]
    stub = StubClient(pages)
    adapter = ERPAdapter(stub)
    assert len(list(adapter.iter_items("stock_transfers", page_size=2))) == 2
    assert len(stub.page_calls) == 1


def test_iter_items_respects_max_pages():
    stub = StubClient()
    adapter = ERPAdapter(stub)
    items = list(adapter.iter_items("stock_transfers", page_size=1, max_pages=3))
    assert len(items) == 3
    assert len(stub.page_calls) == 3


def test_iter_items_rejects_limit_in_params_and_oversize_page():
    adapter = ERPAdapter(StubClient())
    with pytest.raises(ERPValidationError):
        next(adapter.iter_items("stock_transfers", {"limit": 5}))
    with pytest.raises(ERPValidationError):
        next(adapter.iter_items("stock_transfers", page_size=201))
    with pytest.raises(ERPValidationError):
        next(adapter.iter_items("ad_report"))  # 非分页接口


def test_query_caches_and_invalidates_with_ttl():
    clock = Clock()
    cache = TTLCache(ttl_seconds=60, clock=clock)
    stub = StubClient()
    adapter = ERPAdapter(stub, cache=cache)

    adapter.query("stock_transfers", {"limit": 1})
    adapter.query("stock_transfers", {"limit": 1})
    assert len(stub.page_calls) == 1
    assert cache.hits == 1

    clock.advance(61)
    adapter.query("stock_transfers", {"limit": 1})
    assert len(stub.page_calls) == 2

    adapter.invalidate_cache()
    adapter.query("stock_transfers", {"limit": 1})
    assert len(stub.page_calls) == 3


def test_query_raw_caches_report_payload():
    stub = StubClient()
    adapter = ERPAdapter(stub, cache=TTLCache(ttl_seconds=60))
    first = adapter.query_raw("ad_report")
    second = adapter.query_raw("ad_report")
    assert first == second == {"ok": True, "index": 24}
    assert len(stub.raw_calls) == 1


def test_probe_all_covers_25_readonly_contracts():
    stub = StubClient()
    adapter = ERPAdapter(stub)
    results = adapter.probe_all()
    assert len(results) == 25
    assert all(r["ok"] is True and r["status"] == 200 for r in results)
    from src.adapters.erp_contracts import listable_contracts

    assert {r["key"] for r in results} == {c.key for c in listable_contracts()}
    ad_report = next(r for r in results if r["key"] == "ad_report")
    assert ad_report["params"] == {}
    assert ad_report["items"] is None
    inventory = next(r for r in results if r["key"] == "inventory")
    assert inventory["params"] == {"limit": 1}
    assert inventory["total"] == 1


def test_probe_records_failure_details():
    class FailingStub(StubClient):
        def get_raw(self, contract_key: str, params=None) -> dict:
            if contract_key == "ad_traffic":
                raise ERPValidationError("模拟失败：广告维度无效", status=400)
            return super().get_raw(contract_key, params)

    results = ERPAdapter(FailingStub()).probe_all()
    failed = [r for r in results if not r["ok"]]
    assert len(failed) == 1
    assert failed[0]["key"] == "ad_traffic"
    assert failed[0]["status"] == 400
    assert "模拟失败" in failed[0]["error"]
