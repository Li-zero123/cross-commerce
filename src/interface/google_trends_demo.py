"""Google Trends 趋势独立演示页（核心类见 src/adapters/google_trends.py）。

运行：streamlit run src/interface/google_trends_demo.py
原 docs/爬虫/google_trends_demo.py 保留不动。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import plotly.express as px  # noqa: E402
import streamlit as st  # noqa: E402

from src.adapters.google_trends import GoogleTrendsProvider, MARKETPLACES  # noqa: E402


def main() -> None:
    st.set_page_config(page_title="Google Trends 趋势 Demo", layout="wide")
    st.title("Google Trends 趋势分析 Demo")
    st.info("Google Trends 热度为相对归一化指数，不等同于实际搜索量或销量；429 限流时请稍后再试。")

    with st.sidebar:
        st.header("趋势配置")
        keyword = st.text_input("关键词", value="pet water fountain")
        marketplace = st.selectbox("站点", options=list(MARKETPLACES.keys()),
                                   format_func=lambda x: MARKETPLACES[x]["label"])
        timeframe = st.selectbox("时间范围", options=["3m", "6m", "12m", "5y"], index=2)
        run_button = st.button("获取趋势", type="primary", use_container_width=True)

    if run_button:
        if not keyword.strip():
            st.warning("请先输入关键词。")
        else:
            provider = GoogleTrendsProvider()
            with st.spinner("正在获取 Google Trends 数据..."):
                result = provider.fetch(keyword.strip(), marketplace, timeframe)
            st.session_state["trends_result"] = result
            st.session_state["trends_error"] = str(provider.last_error) if provider.last_error else None

    result = st.session_state.get("trends_result")
    err = st.session_state.get("trends_error")
    if err:
        st.error(f"获取失败：{err}（上层选品流程会按显式降级处理）")
    if not result:
        st.caption("暂无趋势数据。")
        return

    direction_map = {"up": "上升 ↑", "down": "下降 ↓", "stable": "相对稳定"}
    c1, c2, c3 = st.columns(3)
    c1.metric("趋势方向", direction_map.get(result["direction"], result["direction"]))
    c2.metric("前后半段均值变化", f'{result["growth"]}%')
    c3.metric("数据来源 / 置信度", f'{result["source"]} / {result["confidence"]}')

    if result["data"]:
        df = pd.DataFrame(result["data"])
        st.plotly_chart(px.line(df, x="date", y="value", title=f'关键词热度：{result["keyword"]}'), width="stretch")
        st.download_button("下载月度 CSV", data=df.to_csv(index=False).encode("utf-8-sig"),
                           file_name="google_trends_monthly.csv", mime="text/csv")
    st.write("峰值月份：", result["peak_months"])
    st.caption(f'变化率公式：{result["formula"]}；数据时间：{result["data_timestamp"]}')


if __name__ == "__main__":
    main()
