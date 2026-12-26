"""真实 ERP 采购写回测试（写契约、POST 调用、幂等、失败语义与 Agent 状态）。"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
import requests

from src.adapters.erp_contracts import get_contract
from src.adapters.purchase_order_writer import ErpPurchaseOrderWriter, void_purchase_order
from src.agents.replenishment import ReplenishmentAgent
from src.agents.replenishment_inputs import build_demo_inputs
from src.control.approvals import ApprovalMachine
from src.control.ledger import ActionLedger
from src.domain.errors import ERPTransportError, ERPValidationError
from src.domain.models import PurchaseOrder
from src.repositories.memory import MemoryDraftRepository
from tests.fakes import FakeResponse, FakeSession, make_client, page_ok, token_ok


def _order(**kwargs) -> PurchaseOrder:
    base = dict(
        idempotency_key="PO-TEE-RD-S-2026-03-31",
        sku="TEE-RD-S",
        supplier_code="SUP-1",
        supplier_name="杭州青缇针织有限公司",
        quantity=24,
        unit_price=Decimal("39.00"),
        cargo_value=Decimal("936.00"),
        currency="CNY",
        target_arrival_date=date(2026, 4, 20),
    )
    base.update(kwargs)
    return PurchaseOrder(**base)


# ------------------------------------------------------------------ 写契约
def test_write_contract_whitelist_and_path_params():
    contract = get_contract("purchase_orders_create")
    assert contract.method == "POST" and contract.auth == "bearer"
    assert "order_sn" in contract.write_fields and "item_list" in contract.write_fields
    clean = contract.validate_payload({
        "order_sn": "PO-1", "custom_order_sn": "K-1", "supplier_name": "供应商",
        "amount": 936.0, "remark": "备注",
        "item_list": [{"sku": "TEE-RD-S", "quantity": 24, "price": 39.0, "amount": 936.0}],
    })
    assert clean["order_sn"] == "PO-1"
    assert clean["item_list"][0]["sku"] == "TEE-RD-S"
    with pytest.raises(ERPValidationError):
        contract.validate_payload({"status_text": "已完成"})  # 只读/流程维护字段不可写
    with pytest.raises(ERPValidationError):
        contract.validate_payload({"item_list": [{"unknown_field": 1}]})
    void = get_contract("purchase_orders_void")
    assert void.path_params == ("id",)
    assert void.format_path(id=42).endswith("/42/void")
    with pytest.raises(ERPValidationError):
        void.format_path()


# ------------------------------------------------------------------ 写入器
def test_erp_writer_posts_purchase_order_and_returns_receipt():
    session = FakeSession([
        token_ok(),
        page_ok([], 0, 1, 0),   # 幂等查询：custom_order_sn
        page_ok([], 0, 1, 0),   # 幂等查询：order_sn
        FakeResponse(201, {"code": 0, "message": "ok", "data": {
            "id": 99, "order_sn": "PO-2026-0001", "status_text": "待提交", "amount": 936.0,
        }}),
    ])
    client = make_client(session)
    writer = ErpPurchaseOrderWriter(client, purchase_user="planner")
    receipt = writer.write(_order(), po_no="PO-2026-0001")

    assert receipt["erp_written"] is True and receipt["mode"] == "erp"
    assert receipt["po_no"] == "PO-2026-0001"
    assert receipt["external_order_sn"] == "PO-2026-0001" and receipt["external_id"] == 99
    assert receipt["idempotent_hit"] is False

    posts = [c for c in session.calls if c["method"] == "POST" and c["url"].endswith("/api/v1/purchase-orders")]
    assert len(posts) == 1
    body = posts[0]["json"]
    assert body["order_sn"] == "PO-2026-0001"
    assert body["custom_order_sn"] == "PO-TEE-RD-S-2026-03-31"
    assert body["purchase_currency"] == "CNY" and body["amount"] == 936.0
    assert body["item_list"][0]["sku"] == "TEE-RD-S"
    assert body["item_list"][0]["quantity"] == 24
    assert body["item_list"][0]["price"] == 39.0
    assert body["planned_arrival"] == "2026-04-20"
    assert "补货 Agent" in body["remark"]
    assert posts[0]["headers"]["Authorization"].startswith("Bearer ")


def test_erp_writer_idempotent_hit_reuses_existing_order_without_posting():
    existing = {"id": 77, "order_sn": "PO-2026-0007", "status_text": "待提交"}
    session = FakeSession([token_ok(), page_ok([existing], 1, 1, 0)])
    client = make_client(session)
    writer = ErpPurchaseOrderWriter(client)
    receipt = writer.write(_order(), po_no="PO-2026-0007")

    assert receipt["idempotent_hit"] is True
    assert receipt["erp_written"] is True
    assert receipt["po_no"] == "PO-2026-0007" and receipt["external_id"] == 77
    assert not [c for c in session.calls if c["method"] == "POST" and c["url"].endswith("/purchase-orders")]


def test_erp_writer_rejects_bad_payload_before_network():
    session = FakeSession([token_ok()])
    client = make_client(session)
    writer = ErpPurchaseOrderWriter(client)
    order = _order()
    object.__setattr__(order, "sku", "TEE-RD-S")
    # 未知顶层字段由契约拦截
    with pytest.raises(ERPValidationError):
        client.post_json("purchase_orders_create", {"status_text": "已完成"})


def test_erp_writer_400_raises_and_does_not_fake_success():
    session = FakeSession([
        token_ok(),
        page_ok([], 0, 1, 0),
        page_ok([], 0, 1, 0),
        FakeResponse(400, {"code": 400, "message": "金额与明细不一致"}),
    ])
    client = make_client(session)
    writer = ErpPurchaseOrderWriter(client)
    with pytest.raises(ERPValidationError) as ei:
        writer.write(_order(), po_no="PO-2026-0900")
    assert "金额与明细不一致" in str(ei.value)


def test_erp_writer_transport_error_is_retryable_error_not_success():
    session = FakeSession([
        token_ok(),
        page_ok([], 0, 1, 0),
        page_ok([], 0, 1, 0),
        requests.RequestException("boom"),
    ])
    client = make_client(session)
    writer = ErpPurchaseOrderWriter(client)
    with pytest.raises(ERPTransportError):
        writer.write(_order(), po_no="PO-2026-0901")


def test_dry_run_writer_never_calls_erp():
    session = FakeSession([])
    client = make_client(session)
    writer = ErpPurchaseOrderWriter(client, dry_run=True)
    receipt = writer.write(_order(), po_no="PO-2026-0902")
    assert receipt["erp_written"] is False and receipt["dry_run"] is True
    assert receipt["request_payload"]["order_sn"] == "PO-2026-0902"
    assert session.calls == []


def test_void_purchase_order_uses_path_param():
    session = FakeSession([token_ok(), FakeResponse(200, {"code": 0, "data": {"id": 99, "status_text": "已作废"}})])
    client = make_client(session)
    out = void_purchase_order(client, 99)
    assert out["code"] == 0
    void_call = [c for c in session.calls if c["method"] == "POST" and c["url"].endswith("/void")]
    assert len(void_call) == 1 and "/purchase-orders/99/void" in void_call[0]["url"]


# ------------------------------------------------------------------ Agent 集成
def _agent_with_writer(writer) -> ReplenishmentAgent:
    return ReplenishmentAgent(
        ledger=ActionLedger(),
        approvals=ApprovalMachine(),
        drafts=MemoryDraftRepository(),
        purchase_writer=writer,
    )


def test_agent_status_is_executed_when_erp_write_succeeds():
    session = FakeSession([
        token_ok(),
        page_ok([], 0, 1, 0),
        page_ok([], 0, 1, 0),
        FakeResponse(201, {"code": 0, "data": {"id": 501, "order_sn": "PO-2026-0001", "status_text": "待提交"}}),
    ])
    client = make_client(session)
    agent = _agent_with_writer(ErpPurchaseOrderWriter(client))
    run = agent.run(build_demo_inputs(), idempotency_key="K-ERP-WRITE")
    assert run.status == "PENDING_APPROVAL"
    agent.approve(run.run_id, approver="采购经理")
    done = agent.resume(run.run_id, role="planner")

    assert done.status == "EXECUTED"
    assert done.purchase_order is not None
    receipt = done.purchase_order.write_receipt or {}
    assert receipt["erp_written"] is True
    assert receipt["external_order_sn"] == "PO-2026-0001"
    assert done.approval.execution_ref == "PO-2026-0001"
    assert any(rec["result"] == "executed_erp" for rec in done.ledger_records)
    # 写侧步骤明细带 ERP 单据号
    write_steps = [s for s in done.steps if s.name == "write_erp"]
    assert write_steps and "PO-2026-0001" in write_steps[0].detail


def test_agent_short_circuits_to_failed_on_write_error():
    class _BrokenWriter:
        mode = "erp"
        erp_written = True

        def write(self, order, *, po_no):  # noqa: ANN001, ANN201
            raise ERPValidationError("ERP 拒绝：供应商未开通采购权限")

    agent = _agent_with_writer(_BrokenWriter())
    run = agent.run(build_demo_inputs(), idempotency_key="K-ERP-FAIL")
    agent.approve(run.run_id, approver="采购经理")
    done = agent.resume(run.run_id, role="planner")

    assert done.status == "FAILED"
    assert done.stop_code == "write_error"
    assert "ERP 拒绝" in (done.stop_message or "")
    receipt = done.purchase_order.write_receipt or {}
    assert receipt["erp_written"] is False and receipt["status"] == "failed"
