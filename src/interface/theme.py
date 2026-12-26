"""全局界面主题（仅外观样式）：统一侧边栏、标题、指标卡、页签、按钮、表格与滚轮视觉。

通过 `inject_theme()` 在每个页面渲染前注入一段 CSS。只改变外观，不改动任何功能逻辑、
控件 key 或页面文本，因此对自动化测试与业务口径无影响。
"""
from __future__ import annotations

import streamlit as st

_THEME_CSS = """
<style>
:root {
  --xr-primary: #4f6ef7;
  --xr-primary-2: #0ea5e9;
  --xr-ink: #0f172a;
  --xr-muted: #64748b;
  --xr-card: #ffffff;
  --xr-border: rgba(15, 23, 42, 0.08);
  --xr-shadow: 0 1px 2px rgba(15, 23, 42, 0.04), 0 10px 28px -20px rgba(15, 23, 42, 0.25);
}

/* ---------- 全局字体与背景 ---------- */
html, body, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
  font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", "Hiragino Sans GB", "Noto Sans SC", system-ui, sans-serif;
  -webkit-font-smoothing: antialiased;
}
[data-testid="stAppViewContainer"] {
  background:
    radial-gradient(1100px 520px at 12% -8%, rgba(79, 110, 247, 0.10), transparent 60%),
    radial-gradient(900px 460px at 100% 0%, rgba(14, 165, 233, 0.08), transparent 55%),
    linear-gradient(180deg, #f7f9fd 0%, #f1f5fb 100%);
}
[data-testid="stHeader"] { background: transparent; }
[data-testid="stDecoration"] { display: none; }
.block-container, [data-testid="stMainBlockContainer"] {
  padding-top: 2.1rem;
  padding-bottom: 3rem;
  max-width: 1480px;
}

/* ---------- 侧边栏 ---------- */
[data-testid="stSidebar"] {
  background: linear-gradient(180deg, #0b1226 0%, #111d42 48%, #16255c 100%);
  border-right: 0;
  box-shadow: 8px 0 32px -24px rgba(2, 6, 23, 0.8);
}
[data-testid="stSidebar"] > div:first-child { padding-top: 1.15rem; }
[data-testid="stSidebar"] h1 {
  color: #ffffff;
  font-size: 1.32rem;
  font-weight: 700;
  letter-spacing: 0.2px;
  margin-bottom: 0.15rem;
}
[data-testid="stSidebar"] p, [data-testid="stSidebar"] small { color: #dbe4ff; }
[data-testid="stSidebar"] [data-testid="stCaptionContainer"],
[data-testid="stSidebar"] .stCaption { color: rgba(219, 228, 255, 0.68) !important; }
[data-testid="stSidebar"] hr { border-color: rgba(255, 255, 255, 0.14) !important; }

/* 侧边栏导航：卡片式选项，选中态发光 */
[data-testid="stSidebar"] [data-testid="stRadio"] > div { gap: 0.32rem; }
[data-testid="stSidebar"] [data-testid="stRadio"] label {
  display: flex;
  align-items: center;
  padding: 0.52rem 0.72rem;
  border-radius: 11px;
  border: 1px solid transparent;
  transition: background 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease, transform 0.15s ease;
  cursor: pointer;
}
[data-testid="stSidebar"] [data-testid="stRadio"] label p {
  color: #e2e8f0 !important;
  font-size: 0.93rem;
  font-weight: 500;
}
[data-testid="stSidebar"] [data-testid="stRadio"] label:hover {
  background: rgba(255, 255, 255, 0.08);
  transform: translateX(1px);
}
[data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) {
  background: linear-gradient(90deg, rgba(79, 110, 247, 0.46), rgba(14, 165, 233, 0.20));
  border-color: rgba(147, 197, 253, 0.42);
  box-shadow: 0 10px 24px -18px rgba(0, 0, 0, 0.9), inset 0 0 0 1px rgba(255, 255, 255, 0.04);
}
[data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) p {
  color: #ffffff !important;
  font-weight: 600;
}

/* ---------- 标题 ---------- */
[data-testid="stMain"] h1 {
  font-size: 1.86rem;
  font-weight: 750;
  letter-spacing: 0.2px;
  color: var(--xr-ink);
  padding-bottom: 0.45rem;
  border-bottom: 1px solid rgba(79, 110, 247, 0.16);
  margin-bottom: 0.65rem;
}
[data-testid="stMain"] h2 { font-size: 1.3rem; font-weight: 700; color: var(--xr-ink); }
[data-testid="stMain"] h3 { font-size: 1.08rem; font-weight: 700; color: #1e293b; }
[data-testid="stMain"] h4, [data-testid="stMain"] h5 { color: #334155; }

/* ---------- 指标卡 ---------- */
[data-testid="stMetric"] {
  background: linear-gradient(180deg, #ffffff 0%, #fbfcff 100%);
  border: 1px solid var(--xr-border);
  border-radius: 14px;
  padding: 0.85rem 1rem 0.9rem;
  box-shadow: var(--xr-shadow);
  transition: transform 0.16s ease, box-shadow 0.2s ease, border-color 0.2s ease;
}
[data-testid="stMetric"]:hover {
  transform: translateY(-1px);
  border-color: rgba(79, 110, 247, 0.28);
  box-shadow: 0 2px 4px rgba(15, 23, 42, 0.05), 0 16px 36px -22px rgba(79, 110, 247, 0.45);
}
[data-testid="stMetric"] [data-testid="stMetricLabel"] p {
  color: var(--xr-muted) !important;
  font-size: 0.8rem;
  font-weight: 500;
  letter-spacing: 0.2px;
}
[data-testid="stMetric"] [data-testid="stMetricValue"] {
  color: #111c44;
  font-weight: 740;
  letter-spacing: -0.2px;
}

/* ---------- 页签 ---------- */
[data-testid="stTabs"] [data-baseweb="tab-list"] {
  gap: 6px;
  border-bottom: 1px solid rgba(15, 23, 42, 0.08);
}
[data-testid="stTabs"] [data-baseweb="tab"] {
  height: auto;
  padding: 0.55rem 0.9rem;
  border-radius: 10px 10px 0 0;
  color: #475569;
  font-weight: 550;
  transition: background 0.16s ease, color 0.16s ease;
}
[data-testid="stTabs"] [data-baseweb="tab"]:hover {
  background: rgba(79, 110, 247, 0.06);
  color: #3346c4;
}
[data-testid="stTabs"] [aria-selected="true"] {
  background: linear-gradient(180deg, rgba(79, 110, 247, 0.10), rgba(79, 110, 247, 0.02));
  color: #3346c4 !important;
  font-weight: 650;
}
[data-testid="stTabs"] [data-baseweb="tab-highlight"] {
  background: linear-gradient(90deg, var(--xr-primary), var(--xr-primary-2));
  height: 3px;
  border-radius: 999px;
}
[data-testid="stTabs"] [data-baseweb="tab-panel"] { padding-top: 0.7rem; }

/* ---------- 按钮 ---------- */
[data-testid="stButton"] button, [data-testid="stDownloadButton"] button, [data-testid="stFormSubmitButton"] button {
  border-radius: 10px;
  font-weight: 600;
  transition: transform 0.12s ease, box-shadow 0.18s ease, background 0.18s ease, border-color 0.18s ease;
}
[data-testid="stButton"] button:hover, [data-testid="stDownloadButton"] button:hover {
  transform: translateY(-1px);
  border-color: rgba(79, 110, 247, 0.45);
  box-shadow: 0 8px 20px -14px rgba(79, 110, 247, 0.65);
}
[data-testid="stButton"] button:active, [data-testid="stDownloadButton"] button:active { transform: translateY(0); }
[data-testid="stBaseButton-primary"], button[kind="primary"] {
  background: linear-gradient(135deg, #4f6ef7 0%, #0ea5e9 100%) !important;
  border: 0 !important;
  color: #ffffff !important;
  box-shadow: 0 10px 22px -14px rgba(79, 110, 247, 0.85);
}
[data-testid="stBaseButton-primary"]:hover, button[kind="primary"]:hover {
  filter: brightness(1.04);
}
button[kind="secondary"], [data-testid="stBaseButton-secondary"] {
  background: #ffffff;
  border: 1px solid rgba(15, 23, 42, 0.14);
}

/* ---------- 输入控件 ---------- */
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input,
[data-testid="stDateInput"] input,
[data-testid="stTextArea"] textarea,
[data-baseweb="select"] > div {
  border-radius: 10px !important;
}
[data-testid="stTextInput"] input:focus,
[data-testid="stNumberInput"] input:focus,
[data-testid="stDateInput"] input:focus,
[data-testid="stTextArea"] textarea:focus {
  box-shadow: 0 0 0 3px rgba(79, 110, 247, 0.16);
  border-color: rgba(79, 110, 247, 0.65) !important;
}

/* 主区域单选/复选：胶囊化与选中高亮 */
[data-testid="stMain"] [data-testid="stRadio"] > div { gap: 0.35rem; flex-wrap: wrap; }
[data-testid="stMain"] [data-testid="stRadio"] label {
  padding: 0.34rem 0.72rem;
  border-radius: 999px;
  border: 1px solid transparent;
  transition: background 0.16s ease, border-color 0.16s ease, color 0.16s ease;
}
[data-testid="stMain"] [data-testid="stRadio"] label:hover { background: rgba(79, 110, 247, 0.07); }
[data-testid="stMain"] [data-testid="stRadio"] label:has(input:checked) {
  background: rgba(79, 110, 247, 0.10);
  border-color: rgba(79, 110, 247, 0.32);
}
[data-testid="stMain"] [data-testid="stRadio"] label:has(input:checked) p {
  color: #2f45be;
  font-weight: 650;
}

/* ---------- 折叠面板 / 提示 / 表格 ---------- */
[data-testid="stExpander"] details {
  border: 1px solid var(--xr-border);
  border-radius: 12px;
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
  transition: border-color 0.18s ease, box-shadow 0.18s ease;
}
[data-testid="stExpander"] details:hover { border-color: rgba(79, 110, 247, 0.25); }
[data-testid="stExpander"] summary { padding: 0.55rem 0.85rem; font-weight: 600; color: #334155; }
[data-testid="stAlert"] {
  border-radius: 12px;
  border: 1px solid rgba(15, 23, 42, 0.06);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
}
[data-testid="stDataFrame"] {
  border-radius: 12px;
  overflow: hidden;
  border: 1px solid var(--xr-border);
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
}
[data-testid="stJson"] {
  border-radius: 12px;
  border: 1px solid var(--xr-border);
  background: #ffffff;
}
[data-testid="stVegaLiteChart"], [data-testid="stArrowVegaLiteChart"], .stPlotlyChart {
  background: #ffffff;
  border-radius: 12px;
  border: 1px solid var(--xr-border);
  padding: 0.5rem;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
}

/* 分隔线弱化 */
[data-testid="stMain"] hr { border-color: rgba(15, 23, 42, 0.07); margin: 0.9rem 0; }

/* ---------- 滚动条 ---------- */
::-webkit-scrollbar { width: 10px; height: 10px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb {
  background: rgba(100, 116, 139, 0.32);
  border-radius: 999px;
  border: 2px solid transparent;
  background-clip: padding-box;
}
::-webkit-scrollbar-thumb:hover {
  background: rgba(79, 110, 247, 0.55);
  border: 2px solid transparent;
  background-clip: padding-box;
}
</style>
"""


def inject_theme() -> None:
    """注入全局主题 CSS（幂等，仅影响外观）。"""
    st.markdown(_THEME_CSS, unsafe_allow_html=True)


__all__ = ["inject_theme"]
