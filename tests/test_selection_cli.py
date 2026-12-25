"""选品 CLI 交互界面测试（FR-017）：命令、自然语言路由、退出与单次执行。"""
from src.agents.product_research import ProductResearchAgent
from src.agents.product_research_router import ProductResearchRouter
from src.interface.cli import BANNER, HELP_TEXT, SelectionCLI, main
from tests.test_product_research import (
    FakeAmazon,
    FakeAutocomplete,
    FakeProduct,
    FakeSupplier,
    FakeTrends,
    _trend_payload,
)


def _cli():
    agent = ProductResearchAgent(
        amazon_source=FakeAmazon(),
        trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(),
        autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    return SelectionCLI(ProductResearchRouter(agent))


def test_cli_commands_help_tools_cache_clear_exit():
    cli = _cli()
    out, exit_flag = cli.handle_line("/help")
    assert exit_flag is False and out == HELP_TEXT
    for cmd in ("/help", "/tools", "/clear", "/cache", "/exit"):
        assert cmd in out

    out, _ = cli.handle_line("/tools")
    assert out.count("`") >= 20 and "full_pipeline" in out and "qna" in out
    assert "完整调研" in out and "供应商寻源" in out and "通用问答" in out

    out, _ = cli.handle_line("/cache")
    assert "选品缓存统计" in out and "TTL" in out and "21600s" in out

    out, _ = cli.handle_line("/unknown")
    assert "未知命令" in out

    out, exit_flag = cli.handle_line("/exit")
    assert exit_flag is True and "会话结束" in out
    assert cli.handle_line("   ") == (None, False)


def test_cli_natural_language_full_pipeline_tool_qna_and_history():
    cli = _cli()
    md, exit_flag = cli.handle_line("完整调研 pet water fountain 美国站")
    assert exit_flag is False
    assert "意图：完整调研" in md and "## 完整调研" in md and "选品调研报告" in md
    assert len(cli.history) == 1 and cli.history[0]["route"] == "full_pipeline"

    md2, _ = cli.handle_line("趋势分析 pet water fountain 美国站 过去12个月")
    assert "意图：趋势分析" in md2 and "路由：单工具查询" in md2
    assert "缓存命中：是" in md2 and "结构化结果（JSON）" in md2

    md3, _ = cli.handle_line("亚马逊选品需要注意什么？")
    assert "通用问答" in md3 and "内置知识库" in md3

    hist, _ = cli.handle_line("/history")
    assert "最近会话记录" in hist and "完整调研" in hist and "趋势分析" in hist

    # /cache 显示真实命中；/cache clear 清空
    cache_md, _ = cli.handle_line("/cache")
    assert "命中：" in cache_md and "当前条目：" in cache_md
    cleared, _ = cli.handle_line("/cache clear")
    assert "已清空选品缓存" in cleared
    assert len(cli.router.agent.cache) == 0

    cleared_hist, _ = cli.handle_line("/clear")
    assert "已清空会话历史" in cleared_hist and cli.history == []


def test_cli_run_loop_prints_banner_and_exits_on_command_or_eof():
    cli = _cli()
    inputs = iter(["/help", "/exit"])
    outputs = []
    cli.run(input_fn=lambda prompt: next(inputs), out_fn=outputs.append, prompt="> ")
    assert outputs[0] == BANNER
    assert any("## 命令" in o for o in outputs)
    assert outputs[-1] == "会话结束。"

    cli2 = _cli()
    outputs2 = []
    lines = iter(["趋势分析 pet water fountain", "/exit"])
    cli2.run(input_fn=lambda prompt: next(lines), out_fn=outputs2.append)
    assert any("路由：单工具查询" in o for o in outputs2)

    # EOF（stdin 结束）优雅退出
    def _eof(prompt):
        raise EOFError

    outputs3 = []
    cli2.run(input_fn=_eof, out_fn=outputs3.append)
    assert outputs3[-1] == "会话结束。"


def test_cli_main_single_shot_with_injected_router(monkeypatch, capsys):
    cli = _cli()
    monkeypatch.setattr("src.interface.cli.build_cli_router", lambda: cli.router)
    assert main(["趋势分析", "pet", "water", "fountain"]) == 0
    captured = capsys.readouterr().out
    assert "意图：趋势分析" in captured and "## 趋势分析" in captured

    # 初始化失败返回非 0，不抛堆栈
    def _boom():
        raise RuntimeError("no config")

    monkeypatch.setattr("src.interface.cli.build_cli_router", _boom)
    assert main(["x"]) == 1
