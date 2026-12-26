from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import src.config as config_module
from src.adapters.amazon_autocomplete import AmazonAutocompleteCrawler
from src.adapters.amazon_crawler import AmazonSearchCrawler
from src.adapters.amazon_product import AmazonProductCrawler
from src.adapters.amazon_reviews import AmazonReviewsCrawler
from src.adapters.google_trends import GoogleTrendsProvider
from src.adapters.supplier_1688 import Alibaba1688Crawler
from tests.test_product_research import (
    FakeAmazon,
    FakeAutocomplete,
    FakeProduct,
    FakeSupplier,
    _trend_payload,
)

APP_PATH = str(Path(__file__).resolve().parents[1] / "src" / "interface" / "streamlit_app.py")
AGENT_PAGES = [
    "智能供应链 Agent",
    "选品分析 Agent",
    "财务对账 Agent",
]


@pytest.fixture(autouse=True)
def _fresh_app_env(monkeypatch, tmp_path):
    """与本地 .env / data/state 隔离：使用空凭据配置 + 临时状态目录，并清空 cache_resource。"""
    st.cache_resource.clear()
    monkeypatch.setattr(
        config_module, "load_settings", lambda *a, **k: config_module.Settings(state_dir=tmp_path)
    )
    yield
    st.cache_resource.clear()


def _app() -> AppTest:
    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.run()
    assert not at.exception
    return at


SNAPSHOT_SOURCE = "本地 ERP 快照（离线）"


def _use_snapshot(at: AppTest, *keys: str) -> None:
    """离线测试：把页面数据源切到本地 ERP 快照（默认 TEE-RD-S @ 2026-03-31），避免真实 ERP 调用。"""
    for key in keys or ("repl-source",):
        at.radio(key=key).set_value(SNAPSHOT_SOURCE).run()
        assert not at.exception


def _df_has(at: AppTest, text: str) -> bool:
    """DataFrame 宽表在 repr 中会被截断，按单元格逐列检查。"""
    for df in at.dataframe:
        val = df.value
        if any(text in str(c) for c in val.columns):
            return True
        for col in val.columns:
            if val[col].astype(str).str.contains(text, regex=False).any():
                return True
    return False


def test_default_home_and_navigation_scope():
    at = _app()
    assert at.radio(key="nav-page").value == "工作台首页"
    options = list(at.radio(key="nav-page").options)
    # 3 Agent 首期：已移除广告经营 / 智能售后客服，新增工作台首页 / 审批中心 / 全局审计
    assert [p for p in options if p.endswith("Agent")] == AGENT_PAGES
    assert "广告经营 Agent" not in options
    assert "智能售后客服 Agent" not in options
    assert {"工作台首页", "审批中心", "全局审计"}.issubset(set(options))
    assert len(options) == 8
    assert any("工作台首页" in h.value for h in at.header)
    # 首页 Agent 卡片与快捷入口
    for key in ("home-goto-supply", "home-goto-research", "home-goto-finance",
                "home-quick-supply", "home-quick-research", "home-quick-finance", "home-quick-approval"):
        assert any(b.key == key for b in at.button), key


def test_home_quick_jump_buttons_switch_page_without_exception():
    # 回归：页面内跳转不能在 radio 实例化后写 nav-page，否则抛 StreamlitWidgetAlreadyInstantiatedError
    at = _app()
    at.button(key="home-quick-supply").click().run()
    assert not at.exception
    assert at.radio(key="nav-page").value == "智能供应链 Agent"
    at.radio(key="nav-page").set_value("工作台首页").run()
    at.button(key="home-goto-finance").click().run()
    assert not at.exception
    assert at.radio(key="nav-page").value == "财务对账 Agent"
    at.radio(key="nav-page").set_value("工作台首页").run()
    at.button(key="home-quick-approval").click().run()
    assert not at.exception
    assert at.radio(key="nav-page").value == "审批中心"


def test_system_page_renders_without_exception():
    at = _app()
    at.radio(key="nav-page").set_value("系统状态与接口探测").run()
    assert not at.exception
    assert at.radio(key="nav-page").value == "系统状态与接口探测"
    assert any("未检测到 ERP_APP_ID" in w.value for w in at.warning)
    assert len(at.radio(key="nav-page").options) == 8
    assert ("已登记契约", "30") in {(m.label, m.value) for m in at.metric}
    assert any("28 接口契约台账" in e.label for e in at.expander)


def test_rules_golden_page_all_pass():
    at = _app()
    at.radio(key="nav-page").set_value("规则引擎金样自检").run()
    assert not at.exception
    assert any("规则引擎金样自检" in h.value for h in at.header)
    assert any("金样自检通过" in s.value for s in at.success)
    assert at.error == []


def test_removed_agent_pages_are_not_navigable():
    at = _app()
    options = list(at.radio(key="nav-page").options)
    assert "广告经营 Agent" not in options
    assert "智能售后客服 Agent" not in options


def test_finance_profit_tab_runs_demo():
    at = _app()
    at.radio(key="nav-page").set_value("财务对账 Agent").run()
    assert not at.exception
    assert any("财务对账 Agent" in h.value for h in at.header)
    run_buttons = [b for b in at.button if b.key == "fin-profit-run"]
    assert len(run_buttons) == 1 and not run_buttons[0].disabled
    run_buttons[0].click().run()
    assert not at.exception
    metrics = {(m.label, m.value) for m in at.metric}
    assert ("净销售", "150.00") in metrics
    assert ("贡献利润（广告前）", "120.00") in metrics
    assert ("贡献率", "80.00%") in metrics
    assert any("口径比对：MATCH" in s.value for s in at.success)
    # 扣费范围表含 已扣（合并）/ 未分摊 / 未知
    assert _df_has(at, "已扣（合并）")
    assert _df_has(at, "头程与管理费") and _df_has(at, "未知")
    pa = at.session_state["fin_profit"]
    assert pa.summary.contribution_profit == 120
    assert pa.report.status == "MATCH"
    assert "广告前" in pa.explanation
    # LLM 未配置 → 仍可点击，回退确定性解释
    assert any(b.key == "fin-profit-llm" for b in at.button)
    assert any(d.key == "fin-download-profit" for d in at.get("download_button"))
    next(b for b in at.button if b.key == "fin-profit-llm").click().run()
    assert not at.exception
    assert any("离线确定性解释" in c.value for c in at.caption)


def test_finance_recon_tab_runs_demo_and_history_tab():
    at = _app()
    at.radio(key="nav-page").set_value("财务对账 Agent").run()
    recon_buttons = [b for b in at.button if b.key == "fin-recon-run"]
    assert len(recon_buttons) == 1
    recon_buttons[0].click().run()
    assert not at.exception
    metrics = {(m.label, m.value) for m in at.metric}
    assert ("金额对平", "1 单") in metrics
    assert ("金额差异", "1 单") in metrics
    assert ("有预期无结算", "0 单") in metrics
    assert ("有结算无预期", "1 单") in metrics
    ra = at.session_state["fin_recon"]
    assert len(ra.result.differences) == 1
    assert str(ra.result.differences[0].diff) == "5.00"
    assert ra.result.differences[0].diff_direction == "应收少记"
    assert _df_has(at, "SO-DEMO-0001") and _df_has(at, "应收少记") and _df_has(at, "待核实")
    assert _df_has(at, "SO-DEMO-0003") and _df_has(at, "退款记录一致")
    assert _df_has(at, "SO-DEMO-0004") and _df_has(at, "缺 economics")
    # 商业发票逐单匹配区块：confirmed 一致 / 草稿未确认
    assert any("商业发票逐单匹配" in md.value for md in at.markdown)
    assert _df_has(at, "CI-S-DEMO-0001") and _df_has(at, "已确认发票一致")
    assert _df_has(at, "CI-S-DEMO-0002") and _df_has(at, "仅有草稿发票")
    assert any(d.key == "fin-download-recon" for d in at.get("download_button"))

    # 利润桥也跑一次 → 历史记录 ≥2 → 同参数重跑给出回刷对比
    at.button(key="fin-profit-run").click().run()
    assert not at.exception
    at.button(key="fin-profit-run").click().run()
    assert not at.exception
    pa2 = at.session_state["fin_profit"]
    assert pa2.refresh_delta is not None
    assert any("月末回刷对比" in i.value for i in at.info)
    assert any(b.key == "fin-cmp-run" for b in at.button)
    assert _df_has(at, "FIN-P-")


def test_finance_rebuilt_scenes_classroom_dispute_and_sensitivity():
    at = _app()
    at.radio(key="nav-page").set_value("财务对账 Agent").run()
    assert [t.label for t in at.get("tabs")] == ["口径", "利润桥", "结算对账", "决策分析", "运行历史"]
    # §7.3.1 课堂利润桥一键填充 + 复算 + 缺汇率日期即停
    at.button(key="fin-cl-fill").click().run()
    at.button(key="fin-cl-run").click().run()
    assert not at.exception
    cl = at.session_state["fin_classroom_profit"]
    assert cl.status == "OK" and str(cl.bridge.contribution_profit) == "300.00"
    assert ("贡献率", "35.29%") in {(m.label, m.value) for m in at.metric}
    at.text_input(key="fin-cl-fx-date").set_value("").run()
    at.button(key="fin-cl-run").click().run()
    assert not at.exception
    assert at.session_state["fin_classroom_profit"].status == "STOPPED"

    # §7.3.2 课堂对账：一单多条行膨胀 + 缺费率版本只标待核对
    at.button(key="fin-cr-fill").click().run()
    at.button(key="fin-cr-run").click().run()
    assert not at.exception
    cr = at.session_state["fin_classroom_recon"]
    assert len(cr["result"].row_inflated) == 1
    assert cr["dispute"].status == "待核对"
    assert _df_has(at, "SO-CLASS-001") and _df_has(at, "缺失（待核对）")

    # FR-052 退款成本回转待补证据
    at.selectbox(key="fin-rev-type").set_value("退回可售").run()
    at.button(key="fin-rev-run").click().run()
    assert not at.exception
    assert at.session_state["fin_cost_reversal"].status == "待补证据"

    # §7.3.3 + FR-046/053 敏感性可调 + 多 SKU 合计
    metrics = {(m.label, m.value) for m in at.metric}
    assert ("合计贡献率（正确）", "82.73%") in metrics
    assert ("行均值（仅对照，禁止使用）", "50.00%") in metrics
    at.number_input(key="fin-sens-delta").set_value(100.0).run()
    assert not at.exception

    # FR-050/051 ERP 差异排序三维度 + 费用争议证据清单
    at.button(key="fin-recon-run").click().run()
    assert not at.exception
    assert _df_has(at, "金额影响规模") and _df_has(at, "解决期限") and _df_has(at, "证据完整度")
    at.button(key="fin-dispute-run").click().run()
    assert not at.exception
    assert at.session_state["fin_dispute_evidence"].status == "待核对"


def test_finance_history_compare_uses_same_kind_runs():
    """历史对比只选同类型记录：利润桥与结算对账混合时不得默认错配报 ValueError。"""
    at = _app()
    at.radio(key="nav-page").set_value("财务对账 Agent").run()
    # 构造混合类型运行（利润桥 2 次 + 结算对账 2 次）
    at.button(key="fin-profit-run").click().run()
    at.button(key="fin-profit-run").click().run()
    at.button(key="fin-recon-run").click().run()
    at.button(key="fin-recon-run").click().run()
    assert not at.exception
    assert not at.error
    assert any(b.key == "fin-cmp-run" for b in at.button)
    at.button(key="fin-cmp-run").click().run()
    assert not at.exception
    assert not at.error
    assert at.session_state.get("fin_cmp_delta") is not None


def test_replenishment_page_runs_snapshot_and_approval_flow():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    assert not at.exception
    assert any("智能供应链 Agent" in h.value for h in at.header)
    _use_snapshot(at)
    run_buttons = [b for b in at.button if b.key == "repl-run"]
    assert len(run_buttons) == 1 and not run_buttons[0].disabled
    run_buttons[0].click().run()
    assert not at.exception
    assert any("PENDING_APPROVAL" in s.value for s in at.metric or [])
    assert any("936.00" in s.value for s in at.metric or [])
    approve_buttons = [b for b in at.button if b.label == "批准"]
    assert len(approve_buttons) == 1
    approve_buttons[0].click().run()
    assert not at.exception
    resume_buttons = [b for b in at.button if b.label.startswith("resume")]
    assert len(resume_buttons) == 1
    resume_buttons[0].click().run()
    assert not at.exception
    assert any("EXECUTED_LOCAL" in s.value for s in at.metric or [])


def test_replenishment_execution_details_tolerates_missing_purchase_order():
    """回归：历史运行/早停运行可能没有 purchase_order，执行详情不得因 order.po_no 崩溃。"""
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    _use_snapshot(at)
    run_buttons = [b for b in at.button if b.key == "repl-run"]
    run_buttons[0].click().run()
    assert not at.exception
    assert at.session_state["repl_run"].purchase_order is not None
    at.session_state["repl_run"].purchase_order = None
    at.run()
    assert not at.exception
    assert any("未生成（待审批）" in str(m.value) for m in at.metric)


def _patch_erp_selection_offline(monkeypatch):
    """离线测试默认让 ERP 选品数据源返回空（避免真实访问 ERP）；需要验证 ERP 接入的测试单独注入 Fake。"""
    from src.adapters.erp_selection_data import ErpSelectionData

    def _no_reviews(self, keyword, marketplace="US", max_reviews=5):
        self.last_error = "测试桩：ERP 评论离线"
        self.last_review_meta = {}
        return None

    def _no_quotes(self, keyword, max_quotes=20):
        self.last_error = "测试桩：ERP 报价离线"
        self.last_quote_meta = {}
        return None

    monkeypatch.setattr(ErpSelectionData, "fetch_reviews", _no_reviews)
    monkeypatch.setattr(ErpSelectionData, "fetch_supplier_quotes", _no_quotes)


def test_product_research_page_runs_nine_steps_offline(monkeypatch):
    """AppTest 会 exec 脚本，故在适配器类层面打桩，彻底隔离外网。"""
    _patch_erp_selection_offline(monkeypatch)
    products = FakeAmazon().products
    fp, fa, fs = FakeProduct(), FakeAutocomplete(), FakeSupplier()
    monkeypatch.setattr(
        AmazonSearchCrawler, "search",
        lambda self, keyword, marketplace="US", limit=10: products[:limit],
    )
    monkeypatch.setattr(
        GoogleTrendsProvider, "fetch",
        lambda self, keyword, marketplace="US", timeframe="12m": _trend_payload("up"),
    )
    monkeypatch.setattr(
        AmazonProductCrawler, "fetch",
        lambda self, asin, marketplace="US": fp.fetch(asin, marketplace),
    )
    monkeypatch.setattr(
        AmazonAutocompleteCrawler, "suggest",
        lambda self, keyword, marketplace="US", max_keywords=20: fa.suggest(keyword, marketplace, max_keywords),
    )
    monkeypatch.setattr(
        Alibaba1688Crawler, "search",
        lambda self, keyword, max_results=20: fs.search(keyword, max_results),
    )
    monkeypatch.setattr(
        AmazonReviewsCrawler, "fetch",
        lambda self, asin, marketplace="US", max_reviews=5: None,
    )
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    assert not at.exception
    assert any("选品分析 Agent" in h.value for h in at.header)
    run_buttons = [b for b in at.button if b.label == "运行九步选品调研"]
    assert len(run_buttons) == 1 and not run_buttons[0].disabled
    run_buttons[0].click().run()
    assert not at.exception
    assert any("COMPLETED" in s.value for s in at.metric or [])
    assert any("0/9" in s.value for s in at.metric or [])
    assert len(at.expander) >= 9
    assert any("类目穿透" in e.label for e in at.expander)
    assert any("关键词研究" in e.label for e in at.expander)
    assert any("供应商寻源" in e.label for e in at.expander)
    assert any(d.key == "pr-download-json" for d in at.get("download_button"))


def test_product_research_reference_params_button_fills_price_and_cost(monkeypatch):
    """点击「按品类获取参考参数」应把真实采集中位数回填到售价/成本输入框。"""
    products = FakeAmazon().products
    offers = FakeSupplier().offers
    monkeypatch.setattr(
        AmazonSearchCrawler, "search",
        lambda self, keyword, marketplace="US", limit=10: products[:limit],
    )
    monkeypatch.setattr(
        Alibaba1688Crawler, "search",
        lambda self, keyword, max_results=20: offers[:max_results],
    )
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    assert not at.exception
    at.text_input(key="pr-keyword").set_value("huawei phones").run()
    at.button(key="pr-suggest").click().run()
    assert not at.exception
    assert at.number_input(key="pr-price").value == pytest.approx(34.75)
    assert at.number_input(key="pr-cost").value == pytest.approx(4.93)
    assert any("huawei phones" in s.value for s in at.success)

    # 改关键词后，旧的参考值给出失效提醒而不再当作当前值
    at.text_input(key="pr-keyword").set_value("bluetooth speaker").run()
    assert any("请重新点击" in w.value for w in at.warning)


def test_supply_chain_forecast_tab_runs_snapshot():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    assert not at.exception
    _use_snapshot(at, "fc-source")
    btn = [b for b in at.button if b.key == "fc-run"]
    assert len(btn) == 1
    btn[0].click().run()
    assert not at.exception
    assert any("4.9691" in m.value for m in at.metric or [])
    assert any("上升" in m.value for m in at.metric or [])
    assert any("销量预测基线" in i.value for i in at.info or [])


def test_supply_chain_replenishment_with_forecast_baseline_checkbox():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    _use_snapshot(at)
    at.checkbox(key="repl-use-forecast").set_value(True).run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    assert any("936.00" in m.value for m in at.metric or [])
    assert any("2026-04-20" in str(df.value) for df in at.dataframe)


def test_supply_chain_inventory_tab_runs_snapshot():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    assert not at.exception
    _use_snapshot(at, "inv-source")
    btn = [b for b in at.button if b.key == "inv-run"]
    assert len(btn) == 1
    btn[0].click().run()
    assert not at.exception
    assert any("158" in m.value for m in at.metric or [])  # 可售库存
    assert any("6162.00" in m.value for m in at.metric or [])  # 资金占用
    assert any("待核对" in str(df.value) for df in at.dataframe)
    assert any("仅分析与建议" in i.value for i in at.info or [])


def test_supply_chain_audit_tab_filters_and_policy_version_flow():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception
    # 审计看板：默认展示账本记录与聚合
    assert any("purchase_order" in str(df.value) for df in at.dataframe)
    # 多维过滤：按结果筛选
    at.selectbox(key="audit-result").set_value("pending_approval").run()
    assert not at.exception
    assert any("pending_approval" in str(df.value) for df in at.dataframe)
    # 策略版本：登记 v2-strict（auto 阈值 2000）并激活
    at.text_input(key="pol-version").set_value("v2-strict").run()
    at.number_input(key="pol-auto").set_value(2000.0).run()
    at.button(key="pol-register").click().run()
    assert not at.exception
    assert any("v2-strict" in s.value for s in at.success)
    at.selectbox(key="pol-target").set_value("v2-strict").run()
    at.button(key="pol-activate").click().run()
    assert not at.exception
    assert any("当前激活策略版本：v2-strict" in s.value for s in at.success)
    # 跨版本复算：2808 在 v1=approval(采购经理)、v2-strict=approval 同档但风险阈值变化可见
    assert any("v2-strict" in str(df.value) and "approval" in str(df.value) for df in at.dataframe)


def _patch_selection_sources(monkeypatch, *, trend="up"):
    _patch_erp_selection_offline(monkeypatch)
    products = FakeAmazon().products
    fp, fa, fs = FakeProduct(), FakeAutocomplete(), FakeSupplier()
    monkeypatch.setattr(
        AmazonSearchCrawler, "search",
        lambda self, keyword, marketplace="US", limit=10: products[:limit],
    )
    monkeypatch.setattr(
        GoogleTrendsProvider, "fetch",
        lambda self, keyword, marketplace="US", timeframe="12m": _trend_payload(trend),
    )
    monkeypatch.setattr(
        AmazonProductCrawler, "fetch",
        lambda self, asin, marketplace="US": fp.fetch(asin, marketplace),
    )
    monkeypatch.setattr(
        AmazonAutocompleteCrawler, "suggest",
        lambda self, keyword, marketplace="US", max_keywords=20: fa.suggest(keyword, marketplace, max_keywords),
    )
    monkeypatch.setattr(
        Alibaba1688Crawler, "search",
        lambda self, keyword, max_results=20: fs.search(keyword, max_results),
    )
    monkeypatch.setattr(
        AmazonReviewsCrawler, "fetch",
        lambda self, asin, marketplace="US", max_reviews=5: None,
    )


def test_selection_chat_tab_routes_qna_single_tool_and_full_pipeline(monkeypatch):
    _patch_selection_sources(monkeypatch)
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    assert not at.exception

    # 通用问答（未配置 LLM → 内置知识库降级）
    at.text_area(key="pr-chat-input").set_value("亚马逊选品需要注意什么？").run()
    at.button(key="pr-chat-run").click().run()
    assert not at.exception
    assert any("重点核对" in m.value for m in at.markdown or [])
    assert any("内置知识库" in c.value for c in at.caption or [])

    # 单工具：趋势分析（英国站 3m）→ 只执行趋势阶段
    at.text_area(key="pr-chat-input").set_value("趋势分析 pet water fountain 英国站 过去3个月").run()
    at.button(key="pr-chat-run").click().run()
    assert not at.exception
    assert any("单工具查询" in m.value for m in at.markdown or [])
    assert any("趋势分析" in e.label for e in at.expander)
    assert any("up" in m.value for m in at.metric or [])

    # 完整调研：同步到九步调研页签（st.rerun 后 pr_run 在会话中）
    at.text_area(key="pr-chat-input").set_value("完整调研 pet water fountain 美国站").run()
    at.button(key="pr-chat-run").click().run()
    assert not at.exception
    run = at.session_state["pr_run"]
    assert run.status == "COMPLETED" and len(run.stages) == 9
    assert any("选品调研报告" in m.value for m in at.markdown or [])

    # 清空会话
    at.button(key="pr-chat-clear").click().run()
    assert not at.exception
    assert not any("路由：单工具查询" in m.value or "通用问答" in m.value and "回答来源" in m.value
                   for m in at.markdown or [])


def test_selection_pipeline_records_stage_progress_and_charts_render(monkeypatch):
    _patch_selection_sources(monkeypatch)
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    at.button(key="pr-run").click().run()
    assert not at.exception
    run = at.session_state["pr_run"]
    assert run.status == "COMPLETED"
    assert run.stage("competitor").data["competitors"][0]["price"]
    # 图表元素（竞品价格、评论星级/情感、五维得分、趋势曲线）可正常渲染
    assert any("价格图" in c.value for c in at.caption or [])
    assert any("星级分布图" in c.value for c in at.caption or [])
    assert any("五维得分图" in c.value for c in at.caption or [])


def test_supply_chain_po_write_stub_role_check_and_tracking_ui():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception
    run = at.session_state["repl_run"]
    # FR-027：采购单创建即带状态与审批引用，写回前无 PO 号
    assert run.purchase_order.status == "pending_approval" and run.purchase_order.po_no is None
    assert any("采购单状态" in str(df.value) for df in at.dataframe) or any(
        "pending_approval" in str(df.value) for df in at.dataframe
    )
    # 审批角色鉴权：planner 不能批准
    at.selectbox(key="repl-approval-role").set_value("planner").run()
    at.button(key="repl-approve").click().run()
    assert any("PermissionDenied" in e.value for e in at.error)
    assert at.session_state["repl_run"].status == "PENDING_APPROVAL"
    # approver 角色批准 → 入账 approved
    at.selectbox(key="repl-approval-role").set_value("approver").run()
    at.button(key="repl-approve").click().run()
    assert not at.exception
    run2 = at.session_state["repl_run"]
    assert run2.status == "APPROVED"
    assert run2.ledger_records[-1]["result"] == "approved"
    # resume → 权威校验 + 写 PO 打桩 + 审批单 EXECUTED + 到货步骤
    at.button(key="repl-resume").click().run()
    assert not at.exception
    run3 = at.session_state["repl_run"]
    assert run3.status == "EXECUTED_LOCAL"
    assert run3.purchase_order.po_no == "PO-2026-0001"
    assert run3.purchase_order.status == "confirmed"
    assert run3.approval.state.value == "EXECUTED"
    assert run3.ledger_records[-1]["result"] == "executed_local"
    assert any(b.key == "repl-refresh-tracking" for b in at.button)
    assert any("EXECUTED_LOCAL" in m.value for m in at.metric or [])


def test_workbench_home_and_approval_center_flow():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception

    # 工作台首页：运行索引已记录，待审批 1 单
    at.radio(key="nav-page").set_value("工作台首页").run()
    assert not at.exception
    home_metrics = [(m.label, m.value) for m in at.metric]
    assert ("运行记录", "1") in home_metrics
    assert ("待审批", "1") in home_metrics
    assert _df_has(at, "TEE-RD-S")
    assert any(d.key == "home-download-runs" for d in at.get("download_button"))

    # 审批中心：planner 越权被拒，approver 批准后 resume 执行
    at.radio(key="nav-page").set_value("审批中心").run()
    assert not at.exception
    center_metrics = [(m.label, m.value) for m in at.metric]
    assert ("待审批", "1") in center_metrics
    at.selectbox(key="approval-center-role").set_value("planner").run()
    at.button(key="approval-center-approve").click().run()
    assert any("PermissionDenied" in e.value for e in at.error)
    at.selectbox(key="approval-center-role").set_value("approver").run()
    at.button(key="approval-center-approve").click().run()
    assert not at.exception
    assert any("已批准" in s.value for s in at.success)
    resume_buttons = [b for b in at.button if b.key == "approval-center-resume"]
    assert len(resume_buttons) == 1
    resume_buttons[0].click().run()
    assert not at.exception
    after_metrics = [(m.label, m.value) for m in at.metric]
    assert ("已执行", "1") in after_metrics
    assert any("PO-2026-0001" in s.value for s in at.success)
    assert any(d.key == "approval-center-open-run" for d in at.button)

    # 首页摘要随审批/执行更新
    at.radio(key="nav-page").set_value("工作台首页").run()
    home_after = [(m.label, m.value) for m in at.metric]
    assert ("待审批", "0") in home_after
    assert _df_has(at, "已执行（本地打桩）")


def test_global_audit_records_filters_ledger_and_exports():
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    at.radio(key="nav-page").set_value("财务对账 Agent").run()
    at.button(key="fin-profit-run").click().run()
    assert not at.exception

    at.radio(key="nav-page").set_value("全局审计").run()
    assert not at.exception
    audit_metrics = [(m.label, m.value) for m in at.metric]
    assert ("命中 / 全部记录", "2/2") in audit_metrics
    assert _df_has(at, "TEE-RD-S")
    assert _df_has(at, "SKU-A")
    # 动作账本标签页：账本记录可见
    assert _df_has(at, "purchase_order")
    # 导出中心：四类 JSON 下载按钮
    download_keys = {d.key for d in at.get("download_button")}
    assert {"global-export-runs", "global-export-supply", "global-export-finance", "global-export-ledger"}.issubset(download_keys)

    # 按 Agent 过滤
    at.selectbox(key="global-agent").set_value("财务对账 Agent").run()
    assert not at.exception
    filtered_metrics = [(m.label, m.value) for m in at.metric]
    assert ("命中 / 全部记录", "1/2") in filtered_metrics
    # 按关键字过滤（无匹配）
    at.selectbox(key="global-agent").set_value("全部").run()
    at.text_input(key="global-kw").set_value("不存在的关键字").run()
    assert not at.exception
    assert any("无运行记录" in c.value for c in at.caption)
    # 动作账本按结果过滤
    at.selectbox(key="global-ledger-result").set_value("pending_approval").run()
    assert not at.exception
    ledger_metrics = [(m.label, m.value) for m in at.metric]
    assert ("命中 / 全部记录", "1/1") in ledger_metrics


# ------------------------------------------------- 选品页面重建（11 问题/参数/口径展示）
def test_selection_chat_preset_questions_fill_and_route_supplier_with_filters(monkeypatch):
    _patch_selection_sources(monkeypatch)
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    assert not at.exception
    options = list(at.selectbox(key="pr-chat-preset").options)
    assert len(options) == 11
    assert "1. 完整调研" in options[0] and "11. 通用问答" in options[10]
    at.selectbox(key="pr-chat-preset").set_value(options[7]).run()
    at.button(key="pr-chat-fill").click().run()
    assert not at.exception
    assert "1688" in at.text_area(key="pr-chat-input").value
    at.button(key="pr-chat-run").click().run()
    assert not at.exception
    assert any("单工具查询" in m.value for m in at.markdown)
    assert any("供应商寻源" in e.label for e in at.expander)
    assert any("实际生效参数" in c.value and "supplier_max_price_cny" in c.value for c in at.caption)
    assert any("Alibaba 国际站（本期未接入" in c.value for c in at.caption)


def test_selection_chat_cny_cost_and_asin_sku_questions(monkeypatch):
    _patch_selection_sources(monkeypatch)
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()

    at.text_area(key="pr-chat-input").set_value(
        "宠物饮水机采购成本为 40 元人民币，在亚马逊美国站售价 29.99 美元，扣除佣金、物流和 FBA 费用后，净利润是多少？"
    ).run()
    at.button(key="pr-chat-run").click().run()
    assert not at.exception
    assert any("单工具查询" in m.value for m in at.markdown)
    assert any("实际生效参数" in c.value and "unit_cost_conversion" in c.value for c in at.caption)

    at.text_area(key="pr-chat-input").set_value("亚马逊的 ASIN 和 SKU 有什么区别？请举例说明。").run()
    at.button(key="pr-chat-run").click().run()
    assert not at.exception
    assert any("唯一标识" in m.value and "库存编码" in m.value for m in at.markdown)


def test_selection_pipeline_shows_review_fallback_note_and_score_reasons(monkeypatch):
    _patch_selection_sources(monkeypatch)
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    at.button(key="pr-fill-example").click().run()
    assert not at.exception
    at.button(key="pr-run").click().run()
    assert not at.exception
    # 逐条评论未取得时明确提示回退口径
    assert any("逐条公开评论未取得" in w.value for w in at.warning)
    # 评分表包含各维度得分理由
    assert _df_has(at, "评分理由") and _df_has(at, "评论数中位数")
    # 供应商寻源标明 Alibaba 本期未接入
    assert any("Alibaba 国际站（本期未接入" in c.value for c in at.caption)



def test_selection_pipeline_shows_erp_customer_voice_and_supplier_quotes(monkeypatch, tmp_path):
    from src.adapters.erp_selection_data import ErpSelectionData

    _patch_selection_sources(monkeypatch)
    # 该用例需要页面装配 ERP 选品数据源：仅给凭据占位，所有 ERP 选品方法已打桩，不发起真实请求
    monkeypatch.setattr(
        config_module, "load_settings",
        lambda *a, **k: config_module.Settings(
            state_dir=tmp_path, erp_app_id="test-id", erp_app_secret="test-secret",
        ),
    )

    def _reviews(self, keyword, marketplace="US", max_reviews=5):
        self.last_error = None
        self.last_review_meta = {"matched_skus": ["SKT-OL-L"], "scanned": 20, "total": 20, "truncated": False}
        return {
            "reviews": [{
                "asin": "SO-ERP-1", "sku": "SKT-OL-L", "platform": "Amazon",
                "rating": 5, "title": "很好", "text": "Very quiet pump and easy to clean.",
                "date": "2026-09-16", "verified": None, "helpful": None,
            }],
            "matched_skus": ["SKT-OL-L"], "scanned": 20, "total": 20, "truncated": False,
        }

    def _quotes(self, keyword, max_quotes=20):
        self.last_error = None
        self.last_quote_meta = {"skus_queried": ["SKT-OL-L"], "skus_truncated": False}
        return [{
            "quote_no": "Q-ERP-1", "supplier_code": "S1", "supplier_name": "甲", "sku": "SKT-OL-L",
            "product_name": "针织半身裙", "currency": "CNY", "unit_price": "35.00",
            "minimum_quantity": 100, "minimum_amount": "3500.00", "lead_days": 6,
            "valid_from": "2026-01-01", "valid_to": "2026-12-31", "enabled": True,
            "version": 2, "status": "effective",
        }]

    monkeypatch.setattr(ErpSelectionData, "fetch_reviews", _reviews)
    monkeypatch.setattr(ErpSelectionData, "fetch_supplier_quotes", _quotes)
    at = _app()
    at.radio(key="nav-page").set_value("选品分析 Agent").run()
    at.button(key="pr-run").click().run()
    assert not at.exception
    assert any("ERP 商品评论" in s.value for s in at.success)
    assert any("ERP supplier-quotes" in c.value for c in at.caption)
    assert _df_has(at, "SO-ERP-1") and _df_has(at, "Q-ERP-1")
    assert any(
        "ERP 报价状态" in c.value and "effective 1 条" in c.value for c in at.caption
    )


def test_supply_chain_snapshot_source_runs_offline_and_stop_banner_once():
    """本地 ERP 快照（离线）可一键跑通补货闭环；停止横幅只渲染一次。"""
    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    assert not at.exception
    at.radio(key="repl-source").set_value("本地 ERP 快照（离线）").run()
    assert not at.exception
    assert any("TEE-RD-S @ 2026-03-31" in str(s.value) or "TEE-RD-S @ 2026-03-31" in (s.options or [])
               for s in [at.selectbox(key="repl-snapshot")])
    assert any("离线快照" in c.value for c in at.caption)

    # 预算不足 → 受控停止；停止横幅只在页面顶部出现一次（不再在多个页签各渲染一次）
    at.text_input(key="repl-idem").set_value("SNAP-TEST-STOP-1").run()
    at.number_input(key="repl-budget").set_value(100.0).run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    run = at.session_state["repl_run"]
    assert run.status == "STOPPED" and run.stop_code == "budget_conflict"
    assert len([e for e in at.error if str(e.value).startswith("已停止")]) == 1

    # 预算充足 → PENDING_APPROVAL → 批准 → resume 写 PO 本地打桩
    at.number_input(key="repl-budget").set_value(10000.0).run()
    at.text_input(key="repl-idem").set_value("SNAP-TEST-OK-1").run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    assert at.session_state["repl_run"].status == "PENDING_APPROVAL"
    at.selectbox(key="repl-approval-role").set_value("approver").run()
    at.button(key="repl-approve").click().run()
    at.button(key="repl-resume").click().run()
    assert not at.exception
    run2 = at.session_state["repl_run"]
    assert run2.status == "EXECUTED_LOCAL" and run2.purchase_order.po_no
    assert not any(str(e.value).startswith("已停止") for e in at.error)

    # 计划 / 预测 / 库存同样可走快照离线源
    at.radio(key="plan-source").set_value("本地 ERP 快照（离线）").run()
    at.button(key="plan-run").click().run()
    assert not at.exception and not at.error
    at.radio(key="fc-source").set_value("本地 ERP 快照（离线）").run()
    at.button(key="fc-run").click().run()
    assert not at.exception and not at.error
    at.radio(key="inv-source").set_value("本地 ERP 快照（离线）").run()
    at.button(key="inv-run").click().run()
    assert not at.exception and not at.error


def test_supply_chain_all_local_snapshots_run_and_mark_supplements():
    """四份本地样本（纯 ERP + 3 份含补充）均可跑通到 PENDING_APPROVAL；补充项有显式标注。"""
    from src.adapters.erp_snapshot import list_snapshots

    at = _app()
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    at.radio(key="repl-source").set_value("本地 ERP 快照（离线）").run()
    assert not at.exception
    expected_sups = {s["sku"]: len(s["meta"].get("supplements") or []) for s in list_snapshots()}
    options = list(at.selectbox(key="repl-snapshot").options)
    assert len(options) == len(expected_sups) >= 4
    # 默认选中纯 ERP 样本 TEE-RD-S @ 2026-03-31
    assert "TEE-RD-S @ 2026-03-31" in at.selectbox(key="repl-snapshot").value
    assert any("纯 ERP 只读拉取，无人工补充" in c.value for c in at.caption)

    for idx, label in enumerate(options):
        at.selectbox(key="repl-snapshot").set_value(label).run()
        assert not at.exception
        sku = label.split(" @ ", 1)[0]
        at.text_input(key="repl-idem").set_value(f"LOCAL-SNAP-TEST-{idx}").run()
        at.button(key="repl-run").click().run()
        assert not at.exception, label
        run = at.session_state["repl_run"]
        assert run.status == "PENDING_APPROVAL", (label, run.status, run.stop_code)
        if expected_sups.get(sku, 0) > 0:
            assert any("本地演示补充（非 ERP 实测" in c.value for c in at.caption), label
            assert any("查看本地补充项" in e.label for e in at.expander), label
        else:
            assert any("纯 ERP 只读拉取，无人工补充" in c.value for c in at.caption), label


def test_system_page_shows_observability_metrics_and_state_retention():
    at = _app()
    at.radio(key="nav-page").set_value("系统状态与接口探测").run()
    assert not at.exception
    assert any("可观测性指标" in e.label for e in at.expander)
    assert any("状态目录保留上限" in c.value for c in at.caption)

    # 运行一次离线补货后，指标聚合应出现 agent / supply_chain 调用
    at.radio(key="nav-page").set_value("智能供应链 Agent").run()
    at.radio(key="repl-source").set_value("本地 ERP 快照（离线）").run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    at.radio(key="nav-page").set_value("系统状态与接口探测").run()
    assert not at.exception
    assert _df_has(at, "supply_chain")
    assert _df_has(at, "agent")


def test_global_theme_css_injected_on_all_pages():
    """全局主题美化：每个页面注入统一样式，且不破坏原有页面渲染。"""
    at = _app()
    styles = [m.value for m in at.markdown if "--xr-primary" in m.value]
    assert len(styles) == 1
    assert "[data-testid=\"stSidebar\"]" in styles[0] and "[data-testid=\"stMetric\"]" in styles[0]

    for page in ("选品分析 Agent", "智能供应链 Agent", "财务对账 Agent"):
        at.radio(key="nav-page").set_value(page).run()
        assert not at.exception, page
        assert any("--xr-primary" in m.value for m in at.markdown), page
