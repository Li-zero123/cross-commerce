"""按条数上限归档本地状态目录（data/state），不删除文件。

用法：
  python scripts/prune_state.py                 # 按配置 STATE_RETENTION_MAX_ITEMS（默认 100）执行归档
  python scripts/prune_state.py --max-items 50  # 指定条数上限
  python scripts/prune_state.py --dry-run       # 只预览将归档哪些文件，不移动
  python scripts/prune_state.py --stats         # 只查看各类别当前/已归档数量

规则：
  - runs / finance_runs / checkpoints / drafts 各自保留最新 N 条；
  - 仅终态检查点（EXECUTED_LOCAL / EXECUTED / REJECTED / FAILED / STOPPED）可归档，
    未决/未完成检查点及其引用的草稿始终保留；
  - 超出部分移动到 <state>/_archive/<类别>/，ledger.jsonl 与 policies.json 不动。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import load_settings  # noqa: E402
from src.repositories.state_store import JsonStateStore  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按条数上限归档本地状态目录")
    parser.add_argument("--max-items", type=int, default=None, help="每类保留条数上限（默认取配置）")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不移动文件")
    parser.add_argument("--stats", action="store_true", help="只输出当前/已归档数量")
    args = parser.parse_args(argv)

    settings = load_settings()
    store = JsonStateStore(settings.state_dir)
    if args.stats:
        print(json.dumps({
            "state_dir": str(settings.state_dir),
            "state_retention_max_items": settings.state_retention_max_items,
            "counts": store.state_counts(),
        }, ensure_ascii=False, indent=2))
        return 0
    cap = args.max_items if args.max_items is not None else settings.state_retention_max_items
    report = store.prune(cap, dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
