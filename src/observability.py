"""轻量可观测性：运行耗时 / ERP 调用 / LLM 调用统计（结构化 JSONL，最多保留近期记录）。

设计目标：
- 零依赖、线程安全、失败不影响主流程（所有写入异常静默忽略）；
- 指标落盘 `<state_dir>/metrics.jsonl`，按行追加；文件超过上限自动裁剪为最近部分；
- 汇总按 (category, name) 聚合：调用次数、失败次数、平均耗时、最大耗时、最近时间；
- 不记录任何凭据/请求体/响应体，仅记录分类、名称、耗时、状态与少量非敏感元数据。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

_lock = threading.RLock()
_path: Path | None = None
_memory: list[dict[str, Any]] = []
_MAX_LINES = 5000
_KEEP_LINES = 2000
_MAX_MEMORY = 2000


def configure_metrics(path: Path | str | None) -> None:
    """配置指标 JSONL 落盘路径；传 None 表示仅内存记录（测试默认不落盘）。"""
    global _path
    with _lock:
        _path = Path(path) if path else None
        if _path is not None:
            try:
                _path.parent.mkdir(parents=True, exist_ok=True)
                _rotate_if_needed_locked()
            except OSError:
                pass


def reset_metrics() -> None:
    """清空内存缓存并解除落盘路径（测试隔离用）。"""
    global _path
    with _lock:
        _path = None
        _memory.clear()


def _count_lines_locked(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _rotate_if_needed_locked() -> None:
    if _path is None or not _path.exists():
        return
    if _count_lines_locked(_path) <= _MAX_LINES:
        return
    try:
        lines = _path.read_text(encoding="utf-8").splitlines()
        tail = lines[-_KEEP_LINES:]
        tmp = _path.with_name(_path.name + ".tmp")
        tmp.write_text("\n".join(tail) + "\n", encoding="utf-8")
        tmp.replace(_path)
    except OSError:
        pass


def record_metric(
    category: str,
    name: str,
    *,
    duration_ms: float | None = None,
    status: str = "ok",
    meta: Mapping[str, Any] | None = None,
) -> None:
    """记录一条指标（永不抛异常，避免观测影响主流程）。"""
    try:
        rec: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "category": str(category)[:40],
            "name": str(name)[:80],
            "status": "error" if str(status).lower() in {"error", "failed", "fail"} else "ok",
        }
        if duration_ms is not None:
            try:
                rec["duration_ms"] = round(max(0.0, float(duration_ms)), 2)
            except (TypeError, ValueError):
                pass
        if meta:
            rec["meta"] = {str(k)[:30]: v for k, v in list(meta.items())[:8] if isinstance(v, (str, int, float, bool, type(None)))}
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with _lock:
            if _path is not None:
                try:
                    with _path.open("a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                    if _count_lines_locked(_path) > _MAX_LINES:
                        _rotate_if_needed_locked()
                    return
                except OSError:
                    pass
            _memory.append(rec)
            if len(_memory) > _MAX_MEMORY:
                del _memory[:-_MAX_MEMORY]
    except Exception:  # noqa: BLE001 - 观测失败不得影响业务
        pass


class timed:
    """上下文管理器：`with timed("erp", "products") as slot: ...` 自动记录耗时与异常。"""

    def __init__(self, category: str, name: str, *, meta: Mapping[str, Any] | None = None) -> None:
        self.category = category
        self.name = name
        self.meta: dict[str, Any] = dict(meta or {})
        self.slot: dict[str, Any] = {"status": "ok", "duration_ms": None}

    def __enter__(self) -> dict[str, Any]:
        self._started = time.perf_counter()
        return self.slot

    def __exit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001
        elapsed = (time.perf_counter() - self._started) * 1000.0
        self.slot["duration_ms"] = elapsed
        if exc is not None:
            self.slot["status"] = "error"
            self.meta.setdefault("error", type(exc).__name__)
        record_metric(
            self.category, self.name,
            duration_ms=self.slot.get("duration_ms"),
            status=self.slot.get("status", "ok"),
            meta={**self.meta, **{k: v for k, v in self.slot.items() if k not in {"status", "duration_ms"}}},
        )
        return False  # 不吞异常


def _load_records() -> list[dict[str, Any]]:
    with _lock:
        path = _path
        mem = list(_memory)
    if path is None:
        return mem
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    out.append(item)
    except OSError:
        return []
    return out


def metrics_summary() -> list[dict[str, Any]]:
    """按 (category, name) 聚合返回：调用次数 / 失败 / 平均与最大耗时 / 最近时间。"""
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in _load_records():
        key = (str(rec.get("category") or ""), str(rec.get("name") or ""))
        b = buckets.setdefault(key, {
            "category": key[0], "name": key[1], "calls": 0, "errors": 0,
            "_total_ms": 0.0, "_timed_calls": 0, "max_ms": None, "last_ts": "",
        })
        b["calls"] += 1
        if rec.get("status") == "error":
            b["errors"] += 1
        duration = rec.get("duration_ms")
        if isinstance(duration, (int, float)):
            b["_total_ms"] += float(duration)
            b["_timed_calls"] += 1
            if b["max_ms"] is None or duration > b["max_ms"]:
                b["max_ms"] = round(float(duration), 2)
        ts = str(rec.get("ts") or "")
        if ts > str(b["last_ts"] or ""):
            b["last_ts"] = ts
    rows: list[dict[str, Any]] = []
    for b in buckets.values():
        timed_calls = b.pop("_timed_calls")
        total = b.pop("_total_ms")
        b["avg_ms"] = round(total / timed_calls, 2) if timed_calls else None
        b["error_rate_pct"] = round(b["errors"] / b["calls"] * 100.0, 1) if b["calls"] else None
        rows.append(b)
    rows.sort(key=lambda r: (r["category"], r["name"]))
    return rows


__all__ = ["configure_metrics", "record_metric", "reset_metrics", "timed", "metrics_summary"]
