"""本地状态持久化（JSON 文件）：动作账本 JSONL、草稿回执、运行检查点、财务运行记录、跨 Agent 运行索引。

- 仅写本机状态目录（默认 `data/state/`，可用 APP_STATE_DIR 覆盖），不向 ERP 写任何数据；
- 检查点/草稿/策略/财务运行记录/运行索引使用「临时文件 + os.replace」原子替换；账本按行追加 JSONL；
- 财务运行记录（口径版本化回刷历史）每条独立文件、永不覆盖旧结论（FR-054）；
- 运行索引（runs/）按 run_id 幂等覆盖，保留首次 created_at，仅用于工作台汇总展示；
- 读取账本时跳过损坏行，读取检查点/财务记录/运行索引时跳过损坏文件，避免单条坏数据拖垮全部状态；
- 线程安全（RLock），适配 Streamlit 多会话共享同一 services 实例；
- 保留策略：`prune(max_items)` 按类别保留最新 N 条，超出部分归档到 `<state>/_archive/<类别>/`（不删除）；
  未决/未完成检查点及其引用的草稿受保护，不会被归档。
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

    # ------------------------------------------------------------ 保留策略（条数上限 + 归档）
    @staticmethod
    def _ARCHIVEABLE_CHECKPOINT_IS_TERMINAL(status: str | None) -> bool:
        """仅终态运行检查点可归档；未决/未完成（PENDING_APPROVAL/APPROVED 等）一律受保护。"""
        return str(status or "").upper() in {"EXECUTED_LOCAL", "EXECUTED", "REJECTED", "FAILED", "STOPPED"}

    def _json_sort_key(self, path: Path, fields: tuple[str, ...]) -> tuple[str, float]:
        data = self._read_json(path) or {}
        stamp = ""
        for field in fields:
            value = data.get(field)
            if value:
                stamp = str(value)
                break
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (stamp, mtime)

    def _archive_path(self, category: str, path: Path, archive_root: Path) -> Path:
        dest_dir = archive_root / category
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / path.name
        if dest.exists():
            stem, suffix = path.stem, path.suffix
            index = 1
            while (dest_dir / f"{stem}-{index}{suffix}").exists():
                index += 1
            dest = dest_dir / f"{stem}-{index}{suffix}"
        return dest

    def _prune_category(
        self,
        category: str,
        directory: Path,
        *,
        max_items: int,
        sort_fields: tuple[str, ...],
        protect: Any,
        archive_root: Path,
        dry_run: bool,
    ) -> dict[str, Any]:
        paths = sorted(directory.glob("*.json"))
        protected: list[Path] = []
        plain: list[Path] = []
        for path in paths:
            if protect(path):
                protected.append(path)
            else:
                plain.append(path)
        plain.sort(key=lambda p: self._json_sort_key(p, sort_fields), reverse=True)
        allowed_plain = max(0, max_items - len(protected))
        kept_plain = plain[:allowed_plain]
        to_archive = plain[allowed_plain:]
        archived_names: list[str] = []
        for path in to_archive:
            archived_names.append(path.name)
            if not dry_run:
                dest = self._archive_path(category, path, archive_root)
                os.replace(path, dest)
        return {
            "before": len(paths),
            "kept": len(protected) + len(kept_plain),
            "protected": len(protected),
            "archived": len(archived_names),
            "archived_files": archived_names,
        }

    def prune(self, max_items: int | None = None, *, dry_run: bool = False) -> dict[str, Any]:
        """按条数上限归档旧状态文件（移到 `<state>/_archive/<category>/`，不删除文件）。

        - runs / finance_runs：保留最新 `max_items` 条，其余归档（运行索引仅展示用）；
        - checkpoints：仅终态（EXECUTED_LOCAL/REJECTED/FAILED/STOPPED）可归档；未决/未完成检查点受保护；
          受保护检查点引用的草稿（按 receipt_id 或 idempotency_key）同样受保护，避免破坏审批续跑与幂等索引；
        - drafts：未受保护的旧草稿按创建时间保留最新若干个；
        - ledger.jsonl / policies.json 不参与归档（审计与策略账本保持完整）。
        - max_items <= 0 表示不限制（不执行）。返回逐类别统计。
        """
        cap = int(max_items or 0)
        report: dict[str, Any] = {
            "max_items": cap,
            "dry_run": bool(dry_run),
            "archive_root": str(self.directory / "_archive"),
            "categories": {},
            "archived_total": 0,
        }
        if cap <= 0:
            report["skipped"] = True
            return report
        archive_root = self.directory / "_archive"
        with self._lock:
            # 先处理 checkpoints（终态超限才归档），再依据保留下来的检查点保护草稿
            cp_report = self._prune_category(
                "checkpoints", self._checkpoints_dir, max_items=cap,
                sort_fields=("updated_at",),
                protect=lambda p: not self._ARCHIVEABLE_CHECKPOINT_IS_TERMINAL(
                    ((self._read_json(p) or {}).get("run") or {}).get("status")
                ),
                archive_root=archive_root, dry_run=dry_run,
            )
            report["categories"]["checkpoints"] = cp_report

            protected_receipts: set[str] = set()
            protected_keys: set[str] = set()
            cp_paths = sorted(self._checkpoints_dir.glob("*.json"))
            if dry_run:
                # 预演模式下被计划归档的检查点也视为移除，与实际执行口径一致
                planned = set(cp_report.get("archived_files") or [])
            else:
                planned = set()
            for path in cp_paths:
                if path.name in planned:
                    continue
                raw = self._read_json(path) or {}
                run = raw.get("run") if isinstance(raw.get("run"), dict) else {}
                receipt = run.get("draft_receipt") if isinstance(run.get("draft_receipt"), dict) else {}
                rid = receipt.get("receipt_id")
                if rid:
                    protected_receipts.add(str(rid))
                key = run.get("idempotency_key") or raw.get("idempotency_key")
                if key:
                    protected_keys.add(str(key))

            def _protect_draft(path: Path) -> bool:
                raw = self._read_json(path) or {}
                if str(raw.get("receipt_id") or "") in protected_receipts:
                    return True
                key = raw.get("idempotency_key")
                return bool(key) and str(key) in protected_keys

            report["categories"]["drafts"] = self._prune_category(
                "drafts", self._drafts_dir, max_items=cap,
                sort_fields=("created_at",), protect=_protect_draft,
                archive_root=archive_root, dry_run=dry_run,
            )
            report["categories"]["runs"] = self._prune_category(
                "runs", self._runs_dir, max_items=cap,
                sort_fields=("updated_at", "created_at"), protect=lambda p: False,
                archive_root=archive_root, dry_run=dry_run,
            )
            report["categories"]["finance_runs"] = self._prune_category(
                "finance_runs", self._finance_runs_dir, max_items=cap,
                sort_fields=("recorded_at", "observed_at", "created_at"), protect=lambda p: False,
                archive_root=archive_root, dry_run=dry_run,
            )
            report["archived_total"] = sum(c["archived"] for c in report["categories"].values())
        return report

    def state_counts(self) -> dict[str, int]:
        """统计各类别当前活跃文件数与已归档文件数。"""
        with self._lock:
            counts: dict[str, int] = {}
            for category, directory in (
                ("runs", self._runs_dir),
                ("checkpoints", self._checkpoints_dir),
                ("finance_runs", self._finance_runs_dir),
                ("drafts", self._drafts_dir),
            ):
                counts[category] = len(list(directory.glob("*.json")))
                archive_dir = self.directory / "_archive" / category
                counts[f"{category}_archived"] = len(list(archive_dir.glob("*.json"))) if archive_dir.exists() else 0
            return counts


__all__ = ["JsonStateStore"]
