"""一致性快照与 TTL 缓存。

- TTLCache：通用带过期时间的缓存（ERP 查询缓存、选品缓存 TTL 6 小时等），时钟可注入便于测试；
- SnapshotStore：登记同一观察日采集的数据集，供跨 Agent 复算与追溯；
- capture_erp_snapshot：通过 ERPPort 按契约采集数据集生成快照。
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from src.domain.errors import DataMissingError
from src.domain.models import Snapshot


class TTLCache:
    def __init__(
        self,
        ttl_seconds: float = 300.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        maxsize: int | None = 2048,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        self._ttl = float(ttl_seconds)
        self._clock = clock
        self._maxsize = maxsize
        self._lock = threading.RLock()
        self._data: dict[Any, tuple[float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return default
            expires_at, value = entry
            if self._clock() >= expires_at:
                self._data.pop(key, None)
                self.misses += 1
                return default
            self.hits += 1
            return value

    def set(self, key: Any, value: Any, *, ttl_seconds: float | None = None) -> None:
        ttl = self._ttl if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        with self._lock:
            if self._maxsize is not None and key not in self._data and len(self._data) >= self._maxsize:
                oldest = min(self._data, key=lambda k: self._data[k][0])
                self._data.pop(oldest, None)
            self._data[key] = (self._clock() + ttl, value)

    def invalidate(self, key: Any = None) -> None:
        with self._lock:
            if key is None:
                self._data.clear()
            else:
                self._data.pop(key, None)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"size": len(self._data), "hits": self.hits, "misses": self.misses, "ttl_seconds": self._ttl}

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


def _normalize_as_of(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip())
    raise ValueError(f"无法解析观察日 as_of: {value!r}")


class SnapshotStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshots: dict[str, Snapshot] = {}

    def create(
        self,
        *,
        agent: str,
        as_of: Any,
        datasets: Mapping[str, list[dict[str, Any]]],
        params: Mapping[str, Any] | None = None,
    ) -> Snapshot:
        day = _normalize_as_of(as_of)
        snapshot = Snapshot(
            snapshot_id=f"SNAP-{day:%Y%m%d}-{uuid4().hex[:8].upper()}",
            agent=agent,
            as_of=day,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            datasets={key: [dict(item) for item in records] for key, records in datasets.items()},
            params=dict(params or {}),
        )
        with self._lock:
            self._snapshots[snapshot.snapshot_id] = snapshot
        return snapshot

    def get(self, snapshot_id: str) -> Snapshot:
        with self._lock:
            snapshot = self._snapshots.get(snapshot_id)
        if snapshot is None:
            raise DataMissingError(f"一致性快照不存在: {snapshot_id}")
        return snapshot

    def list(self, agent: str | None = None) -> list[Snapshot]:
        with self._lock:
            snapshots = list(self._snapshots.values())
        if agent is not None:
            snapshots = [s for s in snapshots if s.agent == agent]
        return list(reversed(snapshots))


def capture_erp_snapshot(
    erp: Any,
    store: SnapshotStore,
    *,
    agent: str,
    as_of: Any,
    contract_keys: Sequence[str],
    params_by_key: Mapping[str, Mapping[str, Any]] | None = None,
    page_size: int | None = None,
    max_pages: int | None = None,
) -> Snapshot:
    """按契约采集同一观察日的数据集并登记快照。大数据量接口请务必给 params 条件下推。"""
    params_by_key = params_by_key or {}
    datasets: dict[str, list[dict[str, Any]]] = {}
    for key in contract_keys:
        params = dict(params_by_key.get(key) or {})
        datasets[key] = list(erp.iter_items(key, params, page_size=page_size, max_pages=max_pages))
    return store.create(
        agent=agent,
        as_of=as_of,
        datasets=datasets,
        params={"contract_keys": list(contract_keys), "params_by_key": dict(params_by_key)},
    )
