"""边界与稳健性测试：并发写入、状态重启恢复、长列表分页截断、大金额精度。"""
import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from src.adapters.erp_adapter import ERPAdapter
from src.agents.replenishment import CheckpointStore, ReplenishmentAgent
from src.agents.replenishment_inputs import build_demo_inputs
from src.control.approvals import ApprovalMachine, ApprovalState
from src.control.ledger import ActionLedger
from src.control.policy import PolicyRegistry, PolicyVersion, classify_risk
from src.domain.errors import IdempotencyConflictError
from src.domain.models import ERPPage
from src.repositories.memory import MemoryDraftRepository
from src.repositories.state_store import JsonStateStore
from src.rules.finance_profit import evaluate_order_economics


# ---------------------------------------------------------------- 并发写入
def test_concurrent_draft_save_same_key_same_payload_returns_single_receipt(tmp_path):
    store = JsonStateStore(tmp_path)
    repo = MemoryDraftRepository(store=store)
    barrier = threading.Barrier(8)
    results: list[str] = []

    def _put():
        barrier.wait()
        receipt = repo.save("purchase_order", {"sku": "SKU-A", "qty": 10}, idempotency_key="K-CONCURRENT")
        results.append(receipt.receipt_id)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: _put(), range(8)))

    assert len(set(results)) == 1  # 同键同内容只生成一张草稿
    assert len(repo.list("purchase_order")) == 1
    assert len(list((tmp_path / "drafts").glob("*.json"))) == 1


def test_concurrent_draft_save_same_key_different_payload_conflicts(tmp_path):
    repo = MemoryDraftRepository()  # 纯内存即可验证互斥
    barrier = threading.Barrier(8)
    ok: list[str] = []
    conflicts: list[str] = []

    def _put(i: int):
        barrier.wait()
        try:
            receipt = repo.save("purchase_order", {"sku": "SKU-A", "qty": i}, idempotency_key="K-CONFLICT")
            ok.append(receipt.receipt_id)
        except IdempotencyConflictError as exc:
            conflicts.append(str(exc))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_put, range(8)))

    assert len(ok) == 1 and len(conflicts) == 7
    assert len(repo.list("purchase_order")) == 1


# ---------------------------------------------------------------- 状态重启恢复
def _build_persistent_agent(store: JsonStateStore) -> ReplenishmentAgent:
    ledger = ActionLedger(store=store)
    return ReplenishmentAgent(
        ledger=ledger,
        approvals=ApprovalMachine(),
        drafts=MemoryDraftRepository(store=store),
        policy_registry=PolicyRegistry(store=store, ledger=ledger),
        checkpoints=CheckpointStore(store=store),
        write_side_enabled=False,
        run_store=store,
    )


def test_agent_state_survives_restart_and_idempotency_preserved(tmp_path):
    store = JsonStateStore(tmp_path)
    agent1 = _build_persistent_agent(store)
    run = agent1.run(build_demo_inputs(), idempotency_key="K-RESTART")
    assert run.status == "PENDING_APPROVAL"
    agent1.approve(run.run_id, approver="采购经理", role="approver")
    ledger_count_before = len(agent1.ledger.all_records())
    assert ledger_count_before >= 2

    # 模拟进程重启：丢弃全部内存对象，仅从磁盘 state 重建
    agent2 = _build_persistent_agent(store)
    cp = agent2.checkpoints.get(run.run_id)
    assert cp is not None and cp.run.status == "APPROVED"
    assert cp.run.approval is not None and cp.run.approval.state == ApprovalState.APPROVED
    assert len(agent2.ledger.all_records()) == ledger_count_before
    assert agent2.policy_registry.active().version == "v1"
    assert len(agent2.drafts.list("purchase_order")) == 1

    resumed = agent2.resume(run.run_id, role="planner")
    assert resumed.status == "EXECUTED_LOCAL"
    assert resumed.purchase_order is not None and resumed.purchase_order.po_no == "PO-2026-0001"
    assert resumed.purchase_order.write_receipt["erp_written"] is False

    # 重启后同键同内容重跑：复用已执行运行，不追加账本、不重复分配 PO 号
    ledger_before_repeat = len(agent2.ledger.all_records())
    reused = agent2.run(build_demo_inputs(), idempotency_key="K-RESTART")
    assert reused.run_id == run.run_id and reused.status == "EXECUTED_LOCAL"
    assert len(agent2.ledger.all_records()) == ledger_before_repeat


# ---------------------------------------------------------------- 长列表分页截断
class _LongListClient:
    """模拟百万级长列表：按 offset/limit 返回切片，记录调用次数。"""

    def __init__(self, total: int = 100_000) -> None:
        self.total = total
        self.page_calls: list[dict] = []

    def get_page(self, contract_key: str, params=None) -> ERPPage:
        p = dict(params or {})
        self.page_calls.append(p)
        offset = int(p.get("offset", 0))
        limit = int(p.get("limit", 100))
        items = [{"id": i} for i in range(offset, min(offset + limit, self.total))]
        return ERPPage(contract_key, items, self.total, limit, offset)

    def get_raw(self, contract_key: str, params=None) -> dict:
        raise AssertionError("不应调用 get_raw")


def test_long_list_pagination_stops_at_max_pages_and_total():
    client = _LongListClient(total=100_000)
    adapter = ERPAdapter(client)
    items = list(adapter.iter_items("sales_orders", page_size=100, max_pages=3))
    assert len(items) == 300
    assert [i["id"] for i in items][:2] == [0, 1] and items[-1]["id"] == 299
    assert len(client.page_calls) == 3
    assert [p["offset"] for p in client.page_calls] == [0, 100, 200]

    # 超过契约上限的 page_size 在本地直接被拒绝（不会向服务端发超大 limit）
    from src.adapters.erp_contracts import get_contract
    from src.domain.errors import ERPValidationError

    oversized = _LongListClient(total=100_000)
    with pytest.raises(ERPValidationError):
        list(ERPAdapter(oversized).iter_items("sales_orders", page_size=10_000, max_pages=1))
    assert oversized.page_calls == []

    # 默认页大小按契约上限收敛（<=200），单页不会把长表一次拉回
    contract = get_contract("sales_orders")
    default_client = _LongListClient(total=100_000)
    first_page = list(ERPAdapter(default_client).iter_items("sales_orders", max_pages=1))
    assert default_client.page_calls[0]["limit"] == contract.max_limit <= 200
    assert len(first_page) == contract.max_limit


# ---------------------------------------------------------------- 大金额精度
def _large_order(gross: int, fee: int, cogs: int) -> dict:
    return {
        "id": 1, "order_sn": "SO-BIG", "order_time": "2026-01-10 10:00:00",
        "currency": "USD", "status_text": "已完成", "payment_status": "已支付", "refund_status": "无",
        "item_list": [{"sku": "SKU-A", "quantity": 1}],
        "economics": {
            "order_sn": "SO-BIG", "gross_cents": gross, "refund_cents": 0, "fee_cents": fee,
            "settlement_cents": gross - fee, "cogs_cny_cents": cogs, "fx_cny_per_usd": "7.0",
        },
    }


def test_large_amount_precision_uses_decimal_without_float_drift():
    # 标价 12,345,678,901.23 USD；平台费 1,234,567,890.12；成本 700,000,000,000.00 CNY ÷ 7 = 100,000,000,000.00 USD
    r = evaluate_order_economics(_large_order(
        gross=1_234_567_890_123, fee=123_456_789_012, cogs=70_000_000_000_000,
    ))
    assert r.status == "OK"
    assert r.gross == Decimal("12345678901.23")
    assert r.fee == Decimal("1234567890.12")
    assert r.net_sales == Decimal("12345678901.23")
    assert r.cogs_usd_display == Decimal("100000000000.00")
    # 贡献利润精确到分：12,345,678,901.23 − 1,234,567,890.12 − 100,000,000,000 = -88,888,888,988.89
    assert r.contribution_display == Decimal("-88888888988.89")
    assert r.settlement_identity_ok is True

    # 策略分级用 Decimal 比较，大金额落在最高档且不溢出
    assessment = classify_risk(Decimal("999999999999.99"))
    assert assessment.route.value == "multi_approval"
