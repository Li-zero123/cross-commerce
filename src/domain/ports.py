"""领域端口协议（依赖倒置）：Agent 只依赖这些协议，不直接依赖 requests / Streamlit。"""
from __future__ import annotations

from typing import Any, Iterator, Mapping, Protocol, Sequence, runtime_checkable

from src.domain.models import DraftReceipt, ERPPage, Snapshot


@runtime_checkable
class ERPPort(Protocol):
    def health(self) -> dict[str, Any]: ...

    def me(self) -> dict[str, Any]: ...

    def query(self, contract_key: str, params: Mapping[str, Any] | None = None) -> ERPPage: ...

    def iter_items(
        self,
        contract_key: str,
        params: Mapping[str, Any] | None = None,
        *,
        page_size: int | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]: ...


@runtime_checkable
class SalesRepository(Protocol):
    def list_orders(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...


@runtime_checkable
class InventoryRepository(Protocol):
    def list_inventory(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...

    def list_balances(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...

    def list_transfers(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...


@runtime_checkable
class InTransitRepository(Protocol):
    def list_shipments(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...


@runtime_checkable
class SupplierRepository(Protocol):
    def list_suppliers(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...

    def list_quotes(self, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]: ...


@runtime_checkable
class RuleRepository(Protocol):
    def list_rules(self, domain: str | None = None) -> list[dict[str, Any]]: ...

    def get_rule(self, rule_id: str) -> dict[str, Any] | None: ...


@runtime_checkable
class DraftRepository(Protocol):
    def save(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> DraftReceipt: ...

    def get(self, receipt_id: str) -> DraftReceipt | None: ...

    def list(self, kind: str | None = None) -> list[DraftReceipt]: ...


@runtime_checkable
class LLMPort(Protocol):
    def is_available(self) -> bool: ...

    def complete(self, prompt: str, *, system: str | None = None) -> str: ...


@runtime_checkable
class SnapshotPort(Protocol):
    def create(
        self,
        *,
        agent: str,
        as_of: Any,
        datasets: Mapping[str, list[dict[str, Any]]],
        params: Mapping[str, Any] | None = None,
    ) -> Snapshot: ...

    def get(self, snapshot_id: str) -> Snapshot: ...

    def list(self, agent: str | None = None) -> Sequence[Snapshot]: ...
