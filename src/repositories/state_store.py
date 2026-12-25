"""本地状态持久化（JSON 文件）：动作账本 JSONL、草稿回执、运行检查点、财务运行记录、跨 Agent 运行索引。

- 仅写本机状态目录（默认 `data/state/`，可用 APP_STATE_DIR 覆盖），不向 ERP 写任何数据；
- 检查点/草稿/策略/财务运行记录/运行索引使用「临时文件 + os.replace」原子替换；账本按行追加 JSONL；
- 财务运行记录（口径版本化回刷历史）每条独立文件、永不覆盖旧结论（FR-054）；
- 运行索引（runs/）按 run_id 幂等覆盖，保留首次 created_at，仅用于工作台汇总展示；
- 读取账本时跳过损坏行，读取检查点/财务记录/运行索引时跳过损坏文件，避免单条坏数据拖垮全部状态；
- 线程安全（RLock），适配 Streamlit 多会话共享同一 services 实例。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")


class JsonStateStore:
    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self._drafts_dir = self.directory / "drafts"
        self._checkpoints_dir = self.directory / "checkpoints"
        self._finance_runs_dir = self.directory / "finance_runs"
        self._runs_dir = self.directory / "runs"
        self._ledger_path = self.directory / "ledger.jsonl"
        self._policies_path = self.directory / "policies.json"
        self._lock = threading.RLock()
        self._drafts_dir.mkdir(parents=True, exist_ok=True)
        self._checkpoints_dir.mkdir(parents=True, exist_ok=True)
        self._finance_runs_dir.mkdir(parents=True, exist_ok=True)
        self._runs_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _safe(name: str) -> str:
        cleaned = _SAFE_NAME.sub("_", str(name or ""))
        return cleaned or "unnamed"

    def _atomic_write(self, path: Path, data: dict[str, Any]) -> None:
        tmp = path.with_name(path.name + ".tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------ 动作账本
    def append_ledger(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with self._ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()

    def load_ledger(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._ledger_path.exists():
                return []
            try:
                lines = self._ledger_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
            out: list[dict[str, Any]] = []
            for line in lines:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError:
                    continue  # 跳过损坏行，保留其余记录
                if isinstance(item, dict):
                    out.append(item)
            return out

    # ------------------------------------------------------------ 草稿回执
    def save_draft(self, receipt_id: str, data: dict[str, Any]) -> None:
        path = self._drafts_dir / f"{self._safe(receipt_id)}.json"
        with self._lock:
            self._atomic_write(path, data)

    def load_drafts(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for path in sorted(self._drafts_dir.glob("*.json")):
                data = self._read_json(path)
                if data is not None:
                    out.append(data)
            return out

    # ------------------------------------------------------------ 检查点
    def save_checkpoint(self, run_id: str, data: dict[str, Any]) -> None:
        path = self._checkpoints_dir / f"{self._safe(run_id)}.json"
        with self._lock:
            self._atomic_write(path, data)

    def load_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        path = self._checkpoints_dir / f"{self._safe(run_id)}.json"
        with self._lock:
            return self._read_json(path)

    def list_checkpoints(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for path in sorted(self._checkpoints_dir.glob("*.json")):
                data = self._read_json(path)
                if data is not None:
                    out.append(data)
        out.sort(key=lambda d: str(d.get("updated_at") or ""), reverse=True)
        return out

    # ------------------------------------------------------------ 策略版本注册表
    def save_policy_state(self, data: dict[str, Any]) -> None:
        with self._lock:
            self._atomic_write(self._policies_path, data)

    def load_policy_state(self) -> dict[str, Any] | None:
        with self._lock:
            return self._read_json(self._policies_path)

    # ------------------------------------------------------------ 财务运行记录（FR-054 月末回刷）
    def save_finance_run(self, run_id: str, data: dict[str, Any]) -> None:
        path = self._finance_runs_dir / f"{self._safe(run_id)}.json"
        with self._lock:
            self._atomic_write(path, data)

    def list_finance_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for path in sorted(self._finance_runs_dir.glob("*.json")):
                data = self._read_json(path)
                if data is not None:
                    out.append(data)
        out.sort(key=lambda d: str(d.get("recorded_at") or d.get("created_at") or ""), reverse=True)
        return out

    # ------------------------------------------------------------ 跨 Agent 运行索引
    def save_run_record(self, record: dict[str, Any]) -> dict[str, Any]:
        """按 run_id 幂等写入/更新索引记录；保留首次 created_at，自动维护 updated_at。"""
        run_id = str(record.get("run_id") or "").strip()
        if not run_id:
            raise ValueError("运行索引记录缺少 run_id")
        path = self._runs_dir / f"{self._safe(run_id)}.json"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            existing = self._read_json(path) or {}
            data = {**existing, **dict(record)}
            data["run_id"] = run_id
            if not data.get("created_at"):
                data["created_at"] = now
            data["updated_at"] = now
            self._atomic_write(path, data)
            return data

    def list_run_records(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for path in sorted(self._runs_dir.glob("*.json")):
                data = self._read_json(path)
                if data is not None:
                    out.append(data)
        out.sort(key=lambda d: str(d.get("updated_at") or d.get("created_at") or ""), reverse=True)
        return out


__all__ = ["JsonStateStore"]
