"""Phase 4 工作台：跨 Agent 运行索引、首页汇总、审批中心辅助与导出测试。"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.agents.finance import FinanceAgent
from src.agents.finance_inputs import build_demo_finance_inputs
from src.agents.replenishment import CheckpointStore, ReplenishmentAgent
from src.agents.replenishment_inputs import build_demo_inputs
from src.agents.run_index import (
    AGENT_FINANCE,
    AGENT_RESEARCH,
    AGENT_SUPPLY,
    finance_run_record,
    needs_attention,
    research_run_record,
    status_label,
)
from src.control.approvals import ApprovalMachine
from src.control.ledger import ActionLedger
from src.control.policy import PolicyRegistry
from src.interface.workbench_pages import (
    export_json_bytes,
    filter_run_records,
    summarize_run_records,
)
from src.repositories.memory import MemoryDraftRepository
from src.repositories.state_store import JsonStateStore


def _record(run_id: str, agent: str, status: str, *, summary: str = "s", updated_at: str = "2026-12-25T10:00:00+00:00"):
    labels = {
        AGENT_SUPPLY: "智能供应链 Agent",
        AGENT_RESEARCH: "选品分析 Agent",
        AGENT_FINANCE: "财务对账 Agent",
    }
    return {
        "run_id": run_id,
        "agent_key": agent,
        "agent_label": labels[agent],
        "kind": "k",
        "title": f"title-{run_id}",
        "status": status,
        "status_label": status_label(agent, status),
        "summary": summary,
        "input_summary": "in",
        "created_at": updated_at,
        "updated_at": updated_at,
    }


def test_state_store_run_index_upsert_preserves_created_at_and_skips_corrupt(tmp_path: Path):
    store = JsonStateStore(tmp_path)
    first = store.save_run_record({"run_id": "R-1", "agent_key": AGENT_SUPPLY, "status": "PENDING_APPROVAL"})
    created = first["created_at"]
    assert created and first["updated_at"]
    second = store.save_run_record(
        {"run_id": "R-1", "agent_key": AGENT_SUPPLY, "status": "EXECUTED_LOCAL", "summary": "done"}
    )
    assert second["created_at"] == created
    assert second["status"] == "EXECUTED_LOCAL" and second["summary"] == "done"
    # 同 run_id 只保留一条
    assert len(store.list_run_records()) == 1
    # 新实例可恢复
    assert JsonStateStore(tmp_path).list_run_records()[0]["status"] == "EXECUTED_LOCAL"
    # 损坏文件跳过
    (tmp_path / "runs" / "broken.json").write_text("{not json", encoding="utf-8")
    assert len(store.list_run_records()) == 1
    with pytest.raises(ValueError):
        store.save_run_record({"agent_key": AGENT_SUPPLY})


def test_supply_agent_writes_and_updates_run_index_through_approval_flow(tmp_path: Path):
    store = JsonStateStore(tmp_path)
    agent = ReplenishmentAgent(
        ledger=ActionLedger(),
        approvals=ApprovalMachine(),
        drafts=MemoryDraftRepository(store=store),
        policy_registry=PolicyRegistry(store=store),
        checkpoints=CheckpointStore(store=store),
        run_store=store,
    )
    run = agent.run(build_demo_inputs(), idempotency_key="K-INDEX")
    records = store.list_run_records()
    assert len(records) == 1
    rec = records[0]
    assert rec["run_id"] == run.run_id and rec["agent_key"] == AGENT_SUPPLY
    assert rec["kind"] == "自动补货" and rec["status"] == "PENDING_APPROVAL"
    assert rec["status_label"] == "待审批"
    assert "建议 72 件" in rec["summary"] and "2808.00" in rec["summary"]
    assert rec["meta"]["approval_ref"] == run.approval.request_id

    agent.approve(run.run_id, approver="采购经理", role="approver")
    rec = store.list_run_records()[0]
    assert rec["status"] == "APPROVED" and rec["status_label"] == "已批准待执行"

    agent.resume(run.run_id, role="planner")
    rec = store.list_run_records()[0]
    assert rec["status"] == "EXECUTED_LOCAL"
    assert rec["meta"]["po_no"] == "PO-2026-0001"
    assert "PO PO-2026-0001" in rec["summary"]
    assert rec["created_at"]  # 全程保留首次创建时间
    # 失败/停止记录属于需关注
    stopped = agent.run(build_demo_inputs(budget_limit="100"), idempotency_key="K-STOP")
    stopped_rec = next(r for r in store.list_run_records() if r["run_id"] == stopped.run_id)
    assert stopped_rec["status"] == "STOPPED" and needs_attention(stopped_rec)


def test_finance_agent_writes_run_index_for_profit_and_recon(tmp_path: Path):
    store = JsonStateStore(tmp_path)
    agent = FinanceAgent(state_store=store)
    inputs = build_demo_finance_inputs()
    pa = agent.analyze_profit(inputs)
    ra = agent.reconcile(inputs)
    records = {r["run_id"]: r for r in store.list_run_records()}
    assert set(records) == {pa.run_id, ra.run_id}
    profit = records[pa.run_id]
    assert profit["agent_key"] == AGENT_FINANCE and profit["kind"] == "SKU 利润桥"
    assert profit["status_label"] == "已完成"
    assert "贡献利润" in profit["summary"] and "SKU-A" in profit["title"]
    recon = records[ra.run_id]
    assert recon["kind"] == "结算对账" and "对平" in recon["summary"]
    assert recon["meta"]["caliber_version"] == pa.caliber_version


def test_research_run_record_builder_and_status():
    stages = (
        SimpleNamespace(stage="market_overview", degraded=False, data={}),
        SimpleNamespace(stage="score", degraded=True, data={"total_score": "69.25"}),
    )
    run = SimpleNamespace(
        run_id="RCH-1", keyword="pet water fountain", marketplace="US", status="COMPLETED",
        aborted_reason=None, stages=stages, cache_hits=("trend",), created_at="2026-12-25T10:00:00Z",
    )
    rec = research_run_record(run)
    assert rec["agent_key"] == AGENT_RESEARCH and rec["status_label"] == "已完成"
    assert "阶段 2/9" in rec["summary"] and "显式降级 1" in rec["summary"]
    assert "综合得分 69.25" in rec["summary"]
    assert rec["meta"]["degraded_stages"] == 1 and rec["meta"]["cache_hits"] == 1
    assert rec["created_at"] == "2026-12-25T10:00:00Z"
    aborted = SimpleNamespace(
        run_id="RCH-2", keyword="x", marketplace="UK", status="ABORTED", aborted_reason="趋势下行",
        stages=(), cache_hits=(), created_at="2026-12-25T10:00:00Z",
    )
    rec2 = research_run_record(aborted)
    assert rec2["status_label"] == "提前终止" and needs_attention(rec2)
    assert "趋势下行" in rec2["summary"]


def test_finance_run_record_rate_undefined_mapping():
    snapshot = {
        "run_id": "FIN-P-1", "kind": "profit", "source": "demo", "sku": "SKU-A",
        "date_from": "2026-01-01", "date_to": "2026-01-31",
        "summary": {"net_sales": None, "contribution_rate_pct": None},
        "summary_text": "test", "caliber_version": "fin-caliber-2026.12",
        "recorded_at": "2026-12-25T10:00:00+00:00", "observed_at": "2026-12-25T10:00:00+00:00",
    }
    rec = finance_run_record(snapshot)
    assert rec["status"] == "RATE_UNDEFINED" and rec["status_label"] == "贡献率未定义"


def test_filter_and_summarize_run_records():
    records = [
        _record("R-1", AGENT_SUPPLY, "PENDING_APPROVAL", summary="补货 72 件", updated_at="2026-12-25T10:00:00+00:00"),
        _record("R-2", AGENT_SUPPLY, "FAILED", summary="write_error", updated_at="2026-12-24T10:00:00+00:00"),
        _record("R-3", AGENT_FINANCE, "OK", summary="利润桥 120", updated_at="2026-12-25T11:00:00+00:00"),
        _record("R-4", AGENT_RESEARCH, "ABORTED", summary="趋势下行", updated_at="2026-12-20T11:00:00+00:00"),
    ]
    assert [r["run_id"] for r in filter_run_records(records, agent_label="财务对账 Agent")] == ["R-3"]
    assert [r["run_id"] for r in filter_run_records(records, status_label="提前终止")] == ["R-4"]
    assert [r["run_id"] for r in filter_run_records(records, keyword="补货")] == ["R-1"]
    assert {r["run_id"] for r in filter_run_records(records, attention_only=True)} == {"R-2", "R-4"}
    assert [r["run_id"] for r in filter_run_records(records, date_from=date(2026, 12, 24), date_to=date(2026, 12, 25))] == ["R-1", "R-2", "R-3"]
    summary = summarize_run_records(records)
    assert summary["total"] == 4 and summary["attention"] == 2
    assert summary["by_agent"]["智能供应链 Agent"] == 2
    assert summary["by_status"]["待审批"] == 1


def test_export_json_bytes_handles_decimal_and_unicode():
    payload = {"金额": Decimal("2808.00"), "日期": date(2026, 12, 25), "说明": "补货"}
    decoded = json.loads(export_json_bytes(payload).decode("utf-8"))
    assert decoded == {"金额": "2808.00", "日期": "2026-12-25", "说明": "补货"}
