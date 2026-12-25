"""内存仓储 + JSON 金样仓储。

- 金样目录 `data/golden/` 只读加载，用于离线开发与金样回归；
- 草稿仓储只落内存，不向 ERP 发起任何写操作；
- 同一幂等键 + 相同内容返回同一回执；同键不同内容抛 idempotency_conflict。
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from src.domain.errors import IdempotencyConflictError
from src.domain.models import DraftReceipt


def _filter_records(records: list[dict[str, Any]], filters: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not filters:
        return list(records)
    out: list[dict[str, Any]] = []
    for record in records:
        if all(record.get(k) == v for k, v in filters.items() if v is not None):
            out.append(record)
    return out


class GoldenJsonStore:
    """从 data/golden/<dataset>.json 读取只读金样数据；缺失文件视为空数据集。"""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def path_for(self, dataset: str) -> Path:
        return self.directory / f"{dataset}.json"

    def has(self, dataset: str) -> bool:
        return self.path_for(dataset).exists()

    def load(self, dataset: str) -> list[dict[str, Any]]:
        path = self.path_for(dataset)
        if not path.exists():
            return []
        with path.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
        if isinstance(payload, dict):
            payload = payload.get("items", [])
        if not isinstance(payload, list):
            return []
        return [dict(item) for item in payload if isinstance(item, dict)]


class _GoldenRepository:
    def __init__(self, store: GoldenJsonStore) -> None:
        self._store = store

    def _list(self, dataset: str, filters: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        return _filter_records(self._store.load(dataset), filters)


class MemorySalesRepository(_GoldenRepository):
    def list_orders(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("sales_orders", filters)


class MemoryInventoryRepository(_GoldenRepository):
    def list_inventory(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("inventory", filters)

    def list_balances(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("stock_balances", filters)

    def list_transfers(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("stock_transfers", filters)


class MemoryInTransitRepository(_GoldenRepository):
    def list_shipments(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("shipments", filters)


class MemorySupplierRepository(_GoldenRepository):
    def list_suppliers(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("suppliers", filters)

    def list_quotes(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self._list("supplier_quotes", filters)


class MemoryRuleRepository(_GoldenRepository):
    def list_rules(self, domain: str | None = None) -> list[dict[str, Any]]:
        rules = self._store.load("rules")
        if domain is None:
            return rules
        return [r for r in rules if r.get("domain") == domain]

    def get_rule(self, rule_id: str) -> dict[str, Any] | None:
        for rule in self._store.load("rules"):
            if rule.get("rule_id") == rule_id:
                return rule
        return None


class MemoryDraftRepository:
    """本地草稿仓储：内存态 + 可选 JSON 持久化（传入 store 时落盘，重启后重建幂等索引）；
    绝不调用 ERP 写接口。"""

    def __init__(self, store: Any | None = None) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._receipts: dict[str, DraftReceipt] = {}
        self._idempotency: dict[tuple[str, str], str] = {}
        if store is not None:
            for raw in store.load_drafts():
                receipt = self._receipt_from_dict(raw)
                if receipt is None:
                    continue
                self._receipts[receipt.receipt_id] = receipt
                if receipt.idempotency_key:
                    self._idempotency[(receipt.kind, receipt.idempotency_key)] = receipt.receipt_id

    @staticmethod
    def _receipt_from_dict(raw: Mapping[str, Any]) -> DraftReceipt | None:
        receipt_id = str(raw.get("receipt_id") or "")
        if not receipt_id:
            return None
        payload = raw.get("payload")
        return DraftReceipt(
            receipt_id=receipt_id,
            kind=str(raw.get("kind") or ""),
            status=str(raw.get("status") or "DRAFT"),
            idempotency_key=raw.get("idempotency_key"),
            payload_hash=str(raw.get("payload_hash") or ""),
            payload=dict(payload) if isinstance(payload, Mapping) else {},
            created_at=str(raw.get("created_at") or ""),
        )

    @staticmethod
    def _receipt_to_dict(receipt: DraftReceipt) -> dict[str, Any]:
        return {
            "receipt_id": receipt.receipt_id,
            "kind": receipt.kind,
            "status": receipt.status,
            "idempotency_key": receipt.idempotency_key,
            "payload_hash": receipt.payload_hash,
            "payload": dict(receipt.payload),
            "created_at": receipt.created_at,
        }

    def save(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> DraftReceipt:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self._lock:
            if idempotency_key:
                existing_id = self._idempotency.get((kind, idempotency_key))
                if existing_id is not None:
                    existing = self._receipts[existing_id]
                    if existing.payload_hash != payload_hash:
                        raise IdempotencyConflictError(
                            f"同一幂等键对应不同内容（kind={kind}, key={idempotency_key}）：idempotency_conflict"
                        )
                    return existing
            receipt = DraftReceipt(
                receipt_id=f"DRF-{kind.upper()}-{uuid4().hex[:12].upper()}",
                kind=kind,
                status="DRAFT",
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                payload=dict(payload),
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
            self._receipts[receipt.receipt_id] = receipt
            if idempotency_key:
                self._idempotency[(kind, idempotency_key)] = receipt.receipt_id
            if self._store is not None:
                self._store.save_draft(receipt.receipt_id, self._receipt_to_dict(receipt))
            return receipt

    def get(self, receipt_id: str) -> DraftReceipt | None:
        with self._lock:
            return self._receipts.get(receipt_id)

    def list(self, kind: str | None = None) -> list[DraftReceipt]:
        with self._lock:
            receipts = list(self._receipts.values())
        if kind is not None:
            receipts = [r for r in receipts if r.kind == kind]
        return receipts

    def clear(self) -> None:
        with self._lock:
            self._receipts.clear()
            self._idempotency.clear()
