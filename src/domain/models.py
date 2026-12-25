"""领域模型：分页信封、一致性快照、草稿回执与采购订单。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

PURCHASE_ORDER_STATUSES = ("pending_approval", "confirmed", "rejected", "failed")


@dataclass(frozen=True)
class ERPPage:
    """ERP 列表接口的统一分页信封。meta 保留 summary/as_of 等接口特有顶层字段。"""

    contract_key: str
    items: list[dict[str, Any]]
    total: int | None
    limit: int | None
    offset: int | None
    meta: dict[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.items)

    @property
    def has_more(self) -> bool:
        if self.total is not None and self.offset is not None:
            return self.offset + len(self.items) < self.total
        if self.limit is not None:
            return len(self.items) >= self.limit
        return False


@dataclass(frozen=True)
class Snapshot:
    """一致性快照：同一观察日采集的一组数据集，供跨 Agent 复算与追溯。"""

    snapshot_id: str
    agent: str
    as_of: date
    created_at: str
    datasets: Mapping[str, list[dict[str, Any]]]
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DraftReceipt:
    """本地草稿回执（草稿只落本地状态目录；不调用 ERP 写接口）。"""

    receipt_id: str
    kind: str
    status: str
    idempotency_key: str | None
    payload_hash: str
    payload: Mapping[str, Any]
    created_at: str


@dataclass
class PurchaseOrder:
    """采购订单（FR-027 / FR-029）：创建即带状态与审批引用；审批通过写回成功后分配 PO 号。

    status 取值严格对齐规格 FR-029：pending_approval / confirmed / rejected / failed。
    写回模式默认 local_stub（ERP 未提供采购写接口，按 ACC-015「ERP 写入（打桩）」生成本地回执）。
    """

    idempotency_key: str
    sku: str
    supplier_code: str
    supplier_name: str
    quantity: int
    unit_price: Decimal
    cargo_value: Decimal
    status: str = "pending_approval"
    po_no: str | None = None
    approval_ref: str | None = None
    currency: str = "CNY"
    as_of: date | None = None
    target_arrival_date: date | None = None
    write_mode: str = "local_stub"
    write_receipt: dict[str, Any] | None = None
    created_at: str = ""

    def __post_init__(self) -> None:
        if self.status not in PURCHASE_ORDER_STATUSES:
            raise ValueError(f"非法采购单状态: {self.status!r}（允许：{PURCHASE_ORDER_STATUSES}）")
