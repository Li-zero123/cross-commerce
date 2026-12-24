"""领域模型：分页信封、一致性快照与草稿回执。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping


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
    """本地草稿回执（写侧不启用，永不调用 ERP 写接口）。"""

    receipt_id: str
    kind: str
    status: str
    idempotency_key: str | None
    payload_hash: str
    payload: Mapping[str, Any]
    created_at: str
