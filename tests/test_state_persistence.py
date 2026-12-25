"""本地状态持久化测试：账本 JSONL、草稿、检查点（含审批/运行态）跨实例恢复。"""
from datetime import date
from decimal import Decimal

import pytest

from src.agents.replenishment import CheckpointStore, ReplenishmentAgent
from src.agents.replenishment_codec import decode_run, encode_run
from src.agents.replenishment_inputs import build_demo_inputs
from src.config import STATE_DIR, load_settings
from src.control.approvals import ApprovalMachine
from src.control.ledger import ActionLedger
from src.domain.errors import IdempotencyConflictError
from src.repositories.memory import MemoryDraftRepository
from src.repositories.state_store import JsonStateStore


def _agent(store: JsonStateStore) -> ReplenishmentAgent:
    return ReplenishmentAgent(
        ledger=ActionLedger(store=store),
        approvals=ApprovalMachine(),
        drafts=MemoryDraftRepository(store=store),
        checkpoints=CheckpointStore(store=store),
    )


def test_ledger_persists_across_instances_and_skips_corrupted_lines(tmp_path):
    store = JsonStateStore(tmp_path)
    ledger1 = ActionLedger(store=store)
    ledger1.append(
        action_type="purchase_order", target="SKU-A", risk_level="medium", result="pending_approval",
        policy_version="v1", approval_ref="AP-1", idempotency_key="K1", actor="planner",
        amount=Decimal("2808.00"), detail={"run_id": "R1"},
    )
    ledger1.append(
        action_type="purchase_order", target="SKU-A", risk_level="medium", result="rejected",
        policy_version="v1", actor="planner", amount=Decimal("12.50"), detail={"reason": "预算需复核"},
    )
    # 坏行（半截 JSON）不应拖垮其它记录
    with (tmp_path / "ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{not-json}\n")

    ledger2 = ActionLedger(store=store)
    assert len(ledger2) == 2
    recs = ledger2.all_records()
    assert recs[0].record_id == "LED-000001" and recs[0].amount == Decimal("2808.00")
    assert recs[0].detail == {"run_id": "R1"} and recs[0].created_at.tzinfo is not None
    assert recs[1].result == "rejected"
    nxt = ledger2.append(
        action_type="purchase_order", target="SKU-B", risk_level="low", result="ok",
        policy_version="v1",
    )
    assert nxt.record_id == "LED-000003"  # 序号从持久化记录继续
    assert len(ActionLedger(store=store)) == 3


def test_drafts_persist_and_keep_idempotency_after_restart(tmp_path):
    store = JsonStateStore(tmp_path)
    repo1 = MemoryDraftRepository(store=store)
    first = repo1.save("purchase_order", {"sku": "SKU-A", "suggested_qty": 72}, idempotency_key="K-1")

    repo2 = MemoryDraftRepository(store=store)
    loaded = repo2.list("purchase_order")
    assert [r.receipt_id for r in loaded] == [first.receipt_id]
    assert loaded[0].payload == {"sku": "SKU-A", "suggested_qty": 72}
    same = repo2.save("purchase_order", {"sku": "SKU-A", "suggested_qty": 72}, idempotency_key="K-1")
    assert same.receipt_id == first.receipt_id and len(repo2.list()) == 1
    with pytest.raises(IdempotencyConflictError):
        repo2.save("purchase_order", {"sku": "SKU-A", "suggested_qty": 96}, idempotency_key="K-1")


def test_agent_restart_restores_checkpoint_approval_and_resume(tmp_path):
    store = JsonStateStore(tmp_path)
    agent1 = _agent(store)
    run = agent1.run(build_demo_inputs(), idempotency_key="K-PERSIST")
    run_id = run.run_id
    draft_id = run.draft_receipt.receipt_id
    approval_id = run.approval.request_id

    # 模拟进程重启：全新 store 之上的全新 agent
    restored = CheckpointStore(JsonStateStore(tmp_path)).get(run_id)
    assert restored is not None and restored.state == "PENDING_APPROVAL"
    r = restored.run
    assert r.sku == "TEE-RD-S" and r.status == "PENDING_APPROVAL"
    assert r.decision_metrics["suggested_qty"] == 72 and r.decision_metrics["cargo_value"] == "2808.00"
    assert r.decision_metrics["daily_avg_source"] == "longest_window"
    assert r.forecast is not None and r.forecast.ok and r.forecast.baseline_daily == Decimal("4.0000")
    assert r.supplier_selection is not None
    assert r.supplier_selection.recommended.supplier_code == "SUP-B"
    assert r.supplier_selection.ranked[0].composite_score == Decimal("88.41")
    assert r.policy_result.decision.value == "approval"
    assert r.draft_receipt.receipt_id == draft_id and r.draft_receipt.payload["suggested_qty"] == 72
    assert r.approval.request_id == approval_id and r.approval.amount == Decimal("2808.00")
    assert r.tracking["eta"] == "2026-04-05" and len(r.steps) == 6

    # 编解码无损：再次 encode 与原始编码一致
    assert decode_run(encode_run(r)) == r

    agent2 = _agent(store)
    rerun = agent2.run(build_demo_inputs(), idempotency_key="K-PERSIST")
    assert rerun.status == "PENDING_APPROVAL"
    assert rerun.draft_receipt.receipt_id == draft_id
    assert rerun.approval.request_id == approval_id  # 重启后仍复用同一草稿与审批单
    assert len(agent2.ledger.all_records()) == len(agent1.ledger.all_records())  # 重跑不产生副作用
    assert rerun.ledger_records[-1]["result"] == "pending_approval"
    assert rerun.steps == restored.run.steps

    approved = agent2.approve(run_id, approver="采购经理")
    assert approved.status == "APPROVED"
    assert approved.ledger_records[-1]["result"] == "approved"

    agent3 = _agent(store)
    done = agent3.resume(run_id, role="planner")
    assert done.status == "EXECUTED_LOCAL"
    assert done.ledger_records[-1]["result"] == "executed_local"
    assert done.purchase_order.po_no == "PO-2026-0001"
    assert done.approval.state.value == "EXECUTED"
    persisted = ActionLedger(store=JsonStateStore(tmp_path))
    assert len(persisted) >= 2
    assert persisted.all_records()[-1].result == "executed_local"

    # 重启后再次 resume 幂等：不追加账本、不回退状态、不重复分配 PO 号
    agent4 = _agent(store)
    again = agent4.resume(run_id, role="planner")
    assert again.status == "EXECUTED_LOCAL" and again.purchase_order.po_no == "PO-2026-0001"
    assert len(ActionLedger(store=JsonStateStore(tmp_path))) == len(persisted)


def test_agent_restart_keeps_reject_state(tmp_path):
    store = JsonStateStore(tmp_path)
    run = _agent(store).run(build_demo_inputs(), idempotency_key="K-REJ")
    agent2 = _agent(store)
    rejected = agent2.reject(run.run_id, actor="采购经理", reason="预算需复核")
    assert rejected.status == "REJECTED" and rejected.approval.state.value == "REJECTED"
    agent3 = _agent(store)
    again = agent3.checkpoints.get(run.run_id)
    assert again is not None and again.run.status == "REJECTED"
    assert again.run.approval.reject_reason == "预算需复核"


def test_corrupted_checkpoint_files_are_skipped(tmp_path):
    store = JsonStateStore(tmp_path)
    good = _agent(store).run(build_demo_inputs(), idempotency_key="K-GOOD")
    bad_dir = tmp_path / "checkpoints"
    (bad_dir / "RUN-BAD1.json").write_text("{broken json", encoding="utf-8")
    (bad_dir / "RUN-BAD2.json").write_text('{"run_id": "RUN-BAD2", "run": {"run_id": "x", "as_of": "bad"}}', encoding="utf-8")
    restored = CheckpointStore(JsonStateStore(tmp_path))
    assert restored.get(good.run_id) is not None
    assert len(restored.list()) == 1


def test_settings_state_dir_default_and_env_override(tmp_path):
    assert load_settings({}, load_dotenv_file=False).state_dir == STATE_DIR
    assert load_settings({"APP_STATE_DIR": str(tmp_path)}, load_dotenv_file=False).state_dir == tmp_path
    assert load_settings({}, load_dotenv_file=False).public_summary()["state_dir"] == str(STATE_DIR)
