"""Amazon 搜索爬虫独立演示页（核心类见 src/adapters/amazon_crawler.py）。

运行：streamlit run src/interface/amazon_crawler_demo.py
原 docs/爬虫/amazon_crawler_app.py 保留不动。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from src.adapters.amazon_crawler import (  # noqa: E402
    DEFAULT_DELAY,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    MARKETPLACES,
    AmazonSearchCrawler,
    search_url,
)


def main() -> None:
    st.set_page_config(page_title="Amazon 搜索爬虫 Demo", layout="wide")
    st.title("Amazon 搜索爬虫 Demo")
    st.info("Amazon 可能返回验证码、403 或 503。此示例不会绕过访问限制；返回 0 条商品不代表没有商品。")

    with st.sidebar:
        st.header("采集配置")
        keyword = st.text_input("搜索关键词", value="wireless headphones")
        marketplace = st.selectbox("站点", options=list(MARKETPLACES.keys()))
        limit = st.slider("最多展示商品数", min_value=1, max_value=50, value=10)
        run_button = st.button("开始爬取", type="primary", use_container_width=True)
        st.caption(f"超时 {DEFAULT_TIMEOUT:g}s；最多尝试 {DEFAULT_MAX_RETRIES} 次；基础延迟 {DEFAULT_DELAY:g}s")

    if run_button:
        if not keyword.strip():
            st.warning("请先输入搜索关键词。")
        else:
            url = search_url(keyword.strip(), marketplace)
            st.session_state["crawler_search_url"] = url
            crawler = AmazonSearchCrawler()
            started = time.perf_counter()
            try:
                with st.status("正在执行爬虫……", expanded=True) as box:
                    st.write("① 构造搜索 URL")
                    st.code(url, language="text")
                    results = crawler.search(keyword.strip(), marketplace, limit)
                    st.session_state["crawler_results"] = results
                    st.session_state["crawler_keyword"] = keyword.strip()
                    st.session_state["crawler_error"] = crawler.last_error
                    st.session_state["crawler_status"] = crawler.last_status
                    st.session_state["crawler_attempts"] = crawler.request_attempts
                    st.session_state["crawler_duration"] = time.perf_counter() - started
                    st.session_state["crawler_final_url"] = crawler.last_final_url
                    box.update(
                        label="爬取完成" if results else "请求结束，但没有解析到商品",
                        state="complete" if results else "error",
                    )
            finally:
                crawler.close()

    results = st.session_state.get("crawler_results", [])
    col1, col2, col3 = st.columns(3)
    col1.metric("最后一次 HTTP 状态码", st.session_state.get("crawler_status") or "尚未请求")
    col2.metric("解析商品数", len(results))
    col3.metric("本次 HTTP 尝试次数", st.session_state.get("crawler_attempts", 0))

    if results:
        st.success(f'关键词「{st.session_state.get("crawler_keyword", "")}」共解析到 {len(results)} 条商品。')
        df = pd.DataFrame(results)
        st.dataframe(df, hide_index=True, width="stretch")
        st.download_button("下载 CSV", data=df.to_csv(index=False).encode("utf-8-sig"),
                           file_name="amazon_search_results.csv", mime="text/csv")
        with st.expander("查看原始解析结果（JSON）"):
            st.json(results)
    else:
        err = st.session_state.get("crawler_error")
        if err:
            st.error(f"请求/解析提示：{err}")
        final_url = st.session_state.get("crawler_final_url")
        if final_url and final_url != st.session_state.get("crawler_search_url"):
            st.write("服务器最终响应地址：", final_url)
        if st.session_state.get("crawler_duration") is not None:
            st.caption(f'最近耗时 {st.session_state["crawler_duration"]:.2f} 秒')


if __name__ == "__main__":
    main()
