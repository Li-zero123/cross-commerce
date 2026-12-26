"""选品分析 Agent CLI 交互界面（FR-017）。

用法：
  python -m src.interface.cli                     # 交互模式
  python -m src.interface.cli "趋势分析 pet water fountain 美国站"   # 单次执行并输出 Markdown

命令：/help /tools /clear /cache [/cache clear] /history /exit
自然语言输入经 ProductResearchRouter 路由：完整九步调研 / 单工具查询 / 通用问答，均输出 Markdown。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.product_research import build_default_agent  # noqa: E402
from src.agents.product_research_router import (  # noqa: E402
    ProductResearchRouter,
    format_response_markdown,
)
from src.config import Settings, load_settings  # noqa: E402
from src.rules.intent import (  # noqa: E402
    INTENT_DESCRIPTIONS,
    INTENT_EXAMPLES,
    INTENT_LABELS,
    INTENTS,
)

BANNER = "选品分析 Agent CLI（输入自然语言开始调研；/help 查看命令与示例，/exit 退出）"
HELP_TEXT = """## 命令

| 命令 | 说明 |
|---|---|
| `/help` | 显示本帮助 |
| `/tools` | 列出 11 种意图（完整调研 / 9 个单工具 / 通用问答）与示例 |
| `/clear` | 清空当前会话历史（不影响 6 小时缓存） |
| `/cache` | 查看选品缓存统计（TTL、条数、命中/未命中） |
| `/cache clear` | 清空选品缓存 |
| `/history` | 查看本次会话最近 10 条记录 |
| `/exit` | 退出 |

## 示例输入

- `完整调研 pet water fountain 美国站`
- `趋势分析 pet water fountain 英国站 过去3个月`
- `利润测算 售价 29.99 成本 8.50 目标利润率 25%`
- `宠物饮水机采购成本为 40 元人民币，在亚马逊美国站售价 29.99 美元，净利润是多少？`
- `帮我在 1688 上寻找适合亚马逊美国站的宠物饮水机供应商，采购单价不超过 50 元人民币，起订量不超过 100 件。`
- `关键词研究 宠物饮水机`
- `亚马逊的 ASIN 和 SKU 有什么区别？请举例说明。`

`docs/01_选品调研九步流程业务说明.md` 的 11 个模拟问题均可直接输入（其中 5 含人民币成本自动折算 USD、8 含 1688 预算/起订量过滤）；Web 选品页「智能助手」提供 11 题一键填入。

输出为 Markdown；单工具与完整调研共用 6 小时缓存（命中标注 cached）。
"""


def build_cli_router(settings: Settings | None = None) -> ProductResearchRouter:
    from src.adapters.llm_client import build_llm

    settings = settings or load_settings()
    agent = build_default_agent(cache_ttl_seconds=settings.selection_cache_ttl_seconds)
    llm = build_llm(settings)
    return ProductResearchRouter(
        agent,
        llm=llm,
        default_marketplace=settings.default_site,
        default_target_margin_pct=settings.default_target_margin_pct,
    )


def _tools_markdown() -> str:
    lines = [
        "## 可用意图 / 工具（11 种）",
        "",
        "| 意图 key | 名称 | 说明 | 示例 |",
        "|---|---|---|---|",
    ]
    for key in INTENTS:
        lines.append(
            f"| `{key}` | {INTENT_LABELS[key]} | {INTENT_DESCRIPTIONS[key]} | {INTENT_EXAMPLES[key]} |"
        )
    return "\n".join(lines)


def _cache_markdown(cache: Any) -> str:
    stats = cache.stats() if hasattr(cache, "stats") else {}
    ttl = stats.get("ttl_seconds")
    ttl_text = f"{ttl:.0f}s（约 {ttl / 3600:.1f} 小时）" if isinstance(ttl, (int, float)) else "未知"
    return "\n".join([
        "## 选品缓存统计",
        "",
        f"- TTL：{ttl_text}",
        f"- 当前条目：{stats.get('size', 0)}",
        f"- 命中：{stats.get('hits', 0)}",
        f"- 未命中：{stats.get('misses', 0)}",
    ])


class SelectionCLI:
    """可测试的 CLI 处理器：handle_line 返回 (Markdown 输出或 None, 是否退出)。"""

    max_history = 50

    def __init__(
        self,
        router: ProductResearchRouter,
        *,
        out: Callable[[str], None] = print,
    ) -> None:
        self.router = router
        self.out = out
        self.history: list[dict[str, Any]] = []

    # ------------------------------------------------------------ commands
    def _handle_command(self, line: str) -> tuple[str | None, bool]:
        parts = line.split()
        cmd = parts[0].lower()
        args = [p.lower() for p in parts[1:]]
        if cmd in {"/help", "/?", "/h"}:
            return HELP_TEXT, False
        if cmd == "/tools":
            return _tools_markdown(), False
        if cmd == "/clear":
            count = len(self.history)
            self.history.clear()
            return f"已清空会话历史（{count} 条）；缓存不受影响，清缓存用 /cache clear。", False
        if cmd == "/cache":
            cache = getattr(self.router.agent, "cache", None)
            if cache is None:
                return "当前 Agent 未配置缓存。", False
            if args and args[0] in {"clear", "清空"}:
                before = len(cache)
                cache.invalidate()
                return f"已清空选品缓存（原 {before} 条）。", False
            return _cache_markdown(cache), False
        if cmd == "/history":
            if not self.history:
                return "本次会话暂无历史记录。", False
            rows = ["## 最近会话记录", ""]
            for item in self.history[-10:]:
                rows.append(
                    f"- [{item['route_label']}] {item['intent_label']}：{item['input'][:60]} — {item['summary']}"
                )
            return "\n".join(rows), False
        if cmd in {"/exit", "/quit", "/q"}:
            return "会话结束。", True
        return f"未知命令：{line.split()[0]}（输入 /help 查看可用命令）", False

    # ------------------------------------------------------------ main dispatch
    def handle_line(self, line: str) -> tuple[str | None, bool]:
        text = (line or "").strip()
        if not text:
            return None, False
        if text.startswith("/"):
            return self._handle_command(text)
        try:
            resp = self.router.handle(text)
        except Exception as exc:  # noqa: BLE001 - CLI 不因单条输入崩溃
            return f"执行失败：{type(exc).__name__}: {exc}", False
        markdown = format_response_markdown(resp)
        self.history.append({
            "input": text,
            "intent": resp.intent,
            "intent_label": resp.intent_label,
            "route": resp.route,
            "route_label": resp.route_label,
            "status": resp.status,
            "summary": resp.message or (resp.stage.stage if resp.stage else resp.route),
        })
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]
        return markdown, False

    def run(
        self,
        input_fn: Callable[[str], str] = input,
        out_fn: Callable[[str], None] | None = None,
        *,
        prompt: str = "选品> ",
        banner: bool = True,
    ) -> None:
        write = out_fn or self.out
        if banner:
            write(BANNER)
        while True:
            try:
                line = input_fn(prompt)
            except (EOFError, KeyboardInterrupt):
                write("")
                write("会话结束。")
                return
            output, should_exit = self.handle_line(line)
            if output:
                write(output)
            if should_exit:
                return


def main(argv: Iterable[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        router = build_cli_router()
    except Exception as exc:  # noqa: BLE001
        print(f"初始化失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    cli = SelectionCLI(router)
    if args:
        line = " ".join(args).strip()
        output, _ = cli.handle_line(line)
        if output:
            print(output)
        return 0
    cli.run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
