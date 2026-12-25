import json
from datetime import date

import pytest

from src.config import GOLDEN_DIR
from src.domain.errors import DataMissingError, IdempotencyConflictError
from src.repositories.memory import (
    GoldenJsonStore,
    MemoryDraftRepository,
    MemoryInventoryRepository,
    MemoryRuleRepository,
    MemorySalesRepository,
    MemorySupplierRepository,
)
from src.repositories.snapshot import SnapshotStore, TTLCache, capture_erp_snapshot
from tests.fakes import Clock


class TestGoldenRepositories:
    def test_project_golden_files_load(self):
        store = GoldenJsonStore(GOLDEN_DIR)
        assert store.has("products") and store.has("rules")
        assert len(MemorySalesRepository(store).list_orders()) == 1
        assert len(MemoryInventoryRepository(store).list_inventory()) == 1
        assert len(MemorySupplierRepository(store).list_suppliers()) == 2
        rules = MemoryRuleRepository(store).list_rules()
        assert {r["rule_id"] for r in rules} >= {"BR-REPLENISH-001", "BR-RETURN-001"}

    def test_filters_and_missing_dataset(self, tmp_path):
        (tmp_path / "products.json").write_text(
            json.dumps({"items": [{"id": 1, "sku": "A"}, {"id": 2, "sku": "B"}]}), encoding="utf-8"
        )
        (tmp_path / "rules.json").write_text(
            json.dumps([{"rule_id": "R1", "domain": "fx"}, {"rule_id": "R2", "domain": "ad"}]), encoding="utf-8"
        )
        store = GoldenJsonStore(tmp_path)
        repo = MemoryInventoryRepository(store)
        assert repo.list_balances() == []  # 缺失数据集视为空
        rules = MemoryRuleRepository(store)
        assert [r["rule_id"] for r in rules.list_rules("fx")] == ["R1"]
        assert rules.get_rule("R2")["domain"] == "ad"
        assert rules.get_rule("missing") is None

        sales = MemorySalesRepository(store)
        assert sales.list_orders({"nope": 1}) == []


class TestDraftRepository:
    def test_idempotent_same_key_same_payload(self):
        repo = MemoryDraftRepository()
        payload = {"sku": "A", "qty": 240}
        r1 = repo.save("purchase_draft", payload, idempotency_key="K-1")
        r2 = repo.save("purchase_draft", {"qty": 240, "sku": "A"}, idempotency_key="K-1")
        assert r1.receipt_id == r2.receipt_id
        assert r1.status == "DRAFT"
        assert len(repo.list()) == 1
        assert repo.get(r1.receipt_id) == r1

    def test_same_key_different_payload_conflicts(self):
        repo = MemoryDraftRepository()
        repo.save("purchase_draft", {"sku": "A", "qty": 240}, idempotency_key="K-1")
        with pytest.raises(IdempotencyConflictError) as ei:
            repo.save("purchase_draft", {"sku": "A", "qty": 120}, idempotency_key="K-1")
        assert "idempotency_conflict" in str(ei.value)
        assert len(repo.list()) == 1

    def test_kind_is_part_of_idempotency_scope(self):
        repo = MemoryDraftRepository()
        r1 = repo.save("purchase_draft", {"a": 1}, idempotency_key="K-1")
        r2 = repo.save("ad_experiment", {"a": 1}, idempotency_key="K-1")
        assert r1.receipt_id != r2.receipt_id
        assert len(repo.list("ad_experiment")) == 1
        repo.clear()
        assert repo.list() == []


class TestSnapshotAndCache:
    def test_snapshot_store_create_get_list(self):
        store = SnapshotStore()
        datasets = {"inventory": [{"sku": "A", "qty": 1}]}
        snap = store.create(agent="智能供应链 Agent", as_of="2026-11-29", datasets=datasets, params={"sku": "A"})
        datasets["inventory"].append({"sku": "B", "qty": 2})  # 原列表后续修改不影响快照
        assert snap.as_of == date(2026, 11, 29)
        assert snap.snapshot_id.startswith("SNAP-20261129-")
        assert store.get(snap.snapshot_id).datasets["inventory"] == [{"sku": "A", "qty": 1}]
        assert [s.snapshot_id for s in store.list("智能供应链 Agent")] == [snap.snapshot_id]
        assert store.list("其他 Agent") == []
        with pytest.raises(DataMissingError):
            store.get("SNAP-NOT-EXIST")

    def test_capture_erp_snapshot_uses_erp_port(self):
        class FakeErp:
            def __init__(self):
                self.calls = []

            def iter_items(self, contract_key, params=None, *, page_size=200, max_pages=None):
                self.calls.append((contract_key, dict(params or {}), page_size, max_pages))
                yield {"contract": contract_key, "sku": (params or {}).get("sku")}

        erp = FakeErp()
        store = SnapshotStore()
        snap = capture_erp_snapshot(
            erp,
            store,
            agent="智能供应链 Agent",
            as_of=date(2026, 12, 24),
            contract_keys=["inventory", "shipments"],
            params_by_key={"inventory": {"sku": "DRS-RD-S"}},
            page_size=100,
            max_pages=2,
        )
        assert erp.calls == [("inventory", {"sku": "DRS-RD-S"}, 100, 2), ("shipments", {}, 100, 2)]
        assert snap.datasets["inventory"] == [{"contract": "inventory", "sku": "DRS-RD-S"}]
        assert snap.datasets["shipments"] == [{"contract": "shipments", "sku": None}]

    def test_ttl_cache_expiry_invalidate_and_stats(self):
        clock = Clock()
        cache = TTLCache(ttl_seconds=10, clock=clock)
        cache.set("a", 1)
        assert cache.get("a") == 1
        assert cache.get("missing") is None
        clock.advance(11)
        assert cache.get("a") is None
        assert cache.hits == 1 and cache.misses == 2
        cache.set("b", 2)
        cache.set("c", 3, ttl_seconds=100)
        cache.invalidate("b")
        assert len(cache) == 1
        cache.invalidate()
        assert len(cache) == 0
        assert cache.stats()["ttl_seconds"] == 10

    def test_ttl_cache_rejects_non_positive_ttl(self):
        with pytest.raises(ValueError):
            TTLCache(ttl_seconds=0)
        with pytest.raises(ValueError):
            TTLCache(ttl_seconds=10).set("k", "v", ttl_seconds=-1)

    def test_ttl_cache_maxsize_evicts_oldest(self):
        clock = Clock()
        cache = TTLCache(ttl_seconds=100, clock=clock, maxsize=2)
        cache.set("first", 1)
        clock.advance(1)
        cache.set("second", 2)
        clock.advance(1)
        cache.set("third", 3)
        assert cache.get("first") is None
        assert cache.get("second") == 2
        assert cache.get("third") == 3
