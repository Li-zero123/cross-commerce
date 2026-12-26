"""状态目录条数上限与归档（prune）测试。"""
import json

from src.config import Settings, load_settings
from src.repositories.state_store import JsonStateStore


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _seed_store(tmp_path):
    store = JsonStateStore(tmp_path)
    for i in range(1, 5):
        _write(tmp_path / "runs" / f"RUN-{i}.json", {"run_id": f"RUN-{i}", "updated_at": f"2026-01-0{i}T00:00:00+00:00"})
    for i in range(1, 4):
        _write(tmp_path / "finance_runs" / f"FIN-{i}.json", {"run_id": f"FIN-{i}", "created_at": f"2026-02-0{i}T00:00:00+00:00"})

    # 检查点：3 个终态 + 1 个未决（未决即使更旧也必须保留）
    _write(tmp_path / "checkpoints" / "RUN-OLD1.json", {
        "run_id": "RUN-OLD1", "state": "STOPPED", "updated_at": "2026-01-01T00:00:00+00:00",
        "run": {"status": "STOPPED", "run_id": "RUN-OLD1", "idempotency_key": "K-OLD1",
                "draft_receipt": {"receipt_id": "DRF-OLD1"}},
    })
    _write(tmp_path / "checkpoints" / "RUN-OLD2.json", {
        "run_id": "RUN-OLD2", "state": "EXECUTED_LOCAL", "updated_at": "2026-01-02T00:00:00+00:00",
        "run": {"status": "EXECUTED_LOCAL", "run_id": "RUN-OLD2", "idempotency_key": "K-OLD2",
                "draft_receipt": {"receipt_id": "DRF-OLD2"}},
    })
    _write(tmp_path / "checkpoints" / "RUN-NEW.json", {
        "run_id": "RUN-NEW", "state": "EXECUTED_LOCAL", "updated_at": "2026-01-04T00:00:00+00:00",
        "run": {"status": "EXECUTED_LOCAL", "run_id": "RUN-NEW", "idempotency_key": "K-NEW",
                "draft_receipt": {"receipt_id": "DRF-NEW"}},
    })
    _write(tmp_path / "checkpoints" / "RUN-PENDING.json", {
        "run_id": "RUN-PENDING", "state": "PENDING_APPROVAL", "updated_at": "2025-12-01T00:00:00+00:00",
        "run": {"status": "PENDING_APPROVAL", "run_id": "RUN-PENDING", "idempotency_key": "K-PENDING",
                "draft_receipt": {"receipt_id": "DRF-PENDING"}},
    })

    for i, rid in enumerate(("DRF-OLD1", "DRF-OLD2", "DRF-NEW", "DRF-PENDING", "DRF-ORPHAN"), start=1):
        _write(tmp_path / "drafts" / f"{rid}.json", {
            "receipt_id": rid, "kind": "purchase_order",
            "idempotency_key": f"K-{rid}", "created_at": f"2026-03-0{i}T00:00:00+00:00",
        })
    store.append_ledger({"record_id": "LED-000001", "action_type": "purchase_order", "result": "pending_approval"})
    return store


def test_prune_keeps_newest_and_archives_rest(tmp_path):
    store = _seed_store(tmp_path)
    report = store.prune(2)
    cats = report["categories"]

    # 索引与财务记录：各保留最新 2 条，其余归档
    assert cats["runs"]["before"] == 4 and cats["runs"]["kept"] == 2 and cats["runs"]["archived"] == 2
    assert sorted(cats["runs"]["archived_files"]) == ["RUN-1.json", "RUN-2.json"]
    assert sorted(p.name for p in (tmp_path / "runs").glob("*.json")) == ["RUN-3.json", "RUN-4.json"]
    assert sorted(p.name for p in (tmp_path / "_archive" / "runs").glob("*.json")) == ["RUN-1.json", "RUN-2.json"]

    assert cats["finance_runs"]["before"] == 3 and cats["finance_runs"]["kept"] == 2 and cats["finance_runs"]["archived"] == 1
    assert sorted(p.name for p in (tmp_path / "finance_runs").glob("*.json")) == ["FIN-2.json", "FIN-3.json"]

    # 账本与策略文件不动
    assert len(store.load_ledger()) == 1
    assert (tmp_path / "ledger.jsonl").exists()


def test_prune_protects_pending_checkpoint_and_related_drafts(tmp_path):
    store = _seed_store(tmp_path)
    report = store.prune(2)
    cats = report["categories"]

    # 未决检查点即使更旧也受保护；终态仅保留最新 1 条（cap=2 - 受保护 1）
    active_cps = sorted(p.name for p in (tmp_path / "checkpoints").glob("*.json"))
    assert active_cps == ["RUN-NEW.json", "RUN-PENDING.json"]
    assert cats["checkpoints"]["protected"] == 1
    assert sorted(p.name for p in (tmp_path / "_archive" / "checkpoints").glob("*.json")) == ["RUN-OLD1.json", "RUN-OLD2.json"]
    assert store.load_checkpoint("RUN-PENDING") is not None

    # 草稿：受保护检查点引用的 DRF-PENDING / DRF-NEW 保留；其余超限归档（含孤儿旧草稿）
    active_drafts = sorted(p.name for p in (tmp_path / "drafts").glob("*.json"))
    assert "DRF-PENDING.json" in active_drafts and "DRF-NEW.json" in active_drafts
    for name in ("DRF-OLD1.json", "DRF-OLD2.json", "DRF-ORPHAN.json"):
        assert name not in active_drafts
        assert (tmp_path / "_archive" / "drafts" / name).exists()

    # counts 接口一致
    counts = store.state_counts()
    assert counts["checkpoints"] == 2 and counts["checkpoints_archived"] == 2
    assert counts["drafts"] == 2 and counts["drafts_archived"] == 3
    assert counts["runs"] == 2 and counts["runs_archived"] == 2


def test_prune_dry_run_idempotent_and_disabled(tmp_path):
    store = _seed_store(tmp_path)
    before_runs = sorted(p.name for p in (tmp_path / "runs").glob("*.json"))

    dry = store.prune(2, dry_run=True)
    assert dry["dry_run"] is True and dry["archived_total"] > 0
    assert sorted(p.name for p in (tmp_path / "runs").glob("*.json")) == before_runs
    assert not (tmp_path / "_archive").exists()

    first = store.prune(2)
    assert first["archived_total"] > 0
    second = store.prune(2)
    assert second["archived_total"] == 0

    # 0 / None 视为不限制，不做任何移动
    store2 = JsonStateStore(tmp_path / "fresh")
    _write(tmp_path / "fresh" / "runs" / "R1.json", {"run_id": "R1", "updated_at": "2026-01-01"})
    _write(tmp_path / "fresh" / "runs" / "R2.json", {"run_id": "R2", "updated_at": "2026-01-02"})
    noop = store2.prune(0)
    assert noop.get("skipped") is True and noop["archived_total"] == 0
    assert len(list((tmp_path / "fresh" / "runs").glob("*.json"))) == 2


def test_state_retention_setting_env_and_summary():
    assert Settings().state_retention_max_items == 100
    assert load_settings({"STATE_RETENTION_MAX_ITEMS": "50"}, load_dotenv_file=False).state_retention_max_items == 50
    assert load_settings({"STATE_RETENTION_MAX_ITEMS": "oops"}, load_dotenv_file=False).state_retention_max_items == 100
    assert "state_retention_max_items" in Settings().public_summary()
