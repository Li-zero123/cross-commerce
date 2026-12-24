from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import src.config as config_module

APP_PATH = str(Path(__file__).resolve().parents[1] / "src" / "interface" / "streamlit_app.py")
AGENT_PAGES = [
    "自动补货 Agent",
    "库存优化 Agent",
    "选品分析 Agent",
    "广告经营 Agent",
    "财务对账 Agent",
    "智能售后 Agent",
    "销量预测 Agent",
]


@pytest.fixture(autouse=True)
def _fresh_app_env(monkeypatch):
    """与本地 .env 隔离：使用空凭据配置，并清空 cache_resource 避免跨测试状态泄漏。"""
    st.cache_resource.clear()
    monkeypatch.setattr(config_module, "load_settings", lambda *a, **k: config_module.Settings())
    yield
    st.cache_resource.clear()


def _app() -> AppTest:
    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.run()
    assert not at.exception
    return at


def test_system_page_renders_without_exception():
    at = _app()
    assert at.radio[0].value == "系统状态与接口探测"
    assert any("未检测到 ERP_APP_ID" in w.value for w in at.warning)
    # 系统页 + 规则金样自检页 + 7 个 Agent 入口
    assert len(at.radio[0].options) == 9


def test_rules_golden_page_all_pass():
    at = _app()
    at.radio[0].set_value("规则引擎金样自检").run()
    assert not at.exception
    assert any("规则引擎金样自检" in h.value for h in at.header)
    assert any("金样自检通过" in s.value for s in at.success)
    assert at.error == []


def test_remaining_agent_skeleton_pages_render_without_exception():
    at = _app()
    for page in AGENT_PAGES[1:]:
        at.radio[0].set_value(page).run()
        assert not at.exception, f"{page} 渲染异常: {at.exception}"
        assert any(page in h.value for h in at.header)
        assert len(at.button) >= 1
        assert all(b.disabled for b in at.button)


def test_replenishment_page_runs_demo_and_approval_flow():
    at = _app()
    at.radio[0].set_value("自动补货 Agent").run()
    assert not at.exception
    assert any("自动补货 Agent" in h.value for h in at.header)
    run_buttons = [b for b in at.button if b.label.startswith("运行自动补货 Agent")]
    assert len(run_buttons) == 1 and not run_buttons[0].disabled
    run_buttons[0].click().run()
    assert not at.exception
    assert any("PENDING_APPROVAL" in s.value for s in at.metric or [])
    assert any("2808.00" in s.value for s in at.metric or [])
    approve_buttons = [b for b in at.button if b.label == "批准"]
    assert len(approve_buttons) == 1
    approve_buttons[0].click().run()
    assert not at.exception
    resume_buttons = [b for b in at.button if b.label.startswith("resume")]
    assert len(resume_buttons) == 1
    resume_buttons[0].click().run()
    assert not at.exception
    assert any("EXECUTED_LOCAL" in s.value for s in at.metric or [])
