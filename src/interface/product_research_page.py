"""选品分析 Agent 页面（FR-001 ~ FR-018；01_选品调研九步流程业务说明.md）。

双页签（保留既有入口与交互 key，重排为场景驱动）：
1. 九步选品调研：参数区（含 1688 预算/起订量过滤与逐条评论抽样条数）→ 实时九步步骤条
   （等待 / 运行中 / 完成 / 失败（显式降级）/ 触发终止 / 跳过）→ 结果总览与分步详情图表
   → 证据表、Markdown 报告与 JSON 导出；
2. 智能助手：文档 11 个模拟问题一键填入 → 意图识别（11 类）→ 路由（完整调研 / 单工具 / 通用问答）
   → 按路由分型展示结果；单工具失败降级通用问答并保留诊断。

只读展示，业务计算全部来自 src.rules / src.agents 纯 Python 层，不向任何外部平台写入。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from src.agents.product_research import ResearchRequest, suggest_reference_params  # noqa: E402
from src.rules.intent import INTENT_DESCRIPTIONS, INTENT_LABELS, SIMULATED_QUESTIONS  # noqa: E402
from src.rules.product_research import (  # noqa: E402
    DIMENSION_LABELS,
    FBA_FEE_BY_TIER,
    STAGE_LABELS,
    STAGES,
    parse_price,
)

_PAGE_TITLE = "选品分析 Agent"
_PROGRESS_LABELS = {
    "pending": "等待",
    "running": "运行中",
    "ok": "完成",
    "degraded": "失败（显式降级）",
    "aborted": "触发终止",
    "skipped": "跳过",
}
_PROGRESS_ICONS = {
    "pending": "⏳ 等待",
    "running": "🔄 运行中",
    "ok": "✅ 完成",
    "degraded": "⚠️ 失败（显式降级）",
    "aborted": "⛔ 触发终止",
    "skipped": "⏭️ 跳过",
}
_STATUS_MAP = {"ok": "已完成", "degraded": "显式降级", "aborted": "触发终止", "skipped": "跳过"}

_DATA_SOURCE_CAPTION = (
    "数据源：Amazon 搜索结果页（市场概览）+ 商品详情页（品牌/BSR/类目面包屑/五点/星级分布/Customers say 摘要）"
    "+ 公开评论页（尝试抓取逐条公开评论，遇到登录/风控拦截即显式回退，不绕过）+ 搜索建议 Autocomplete（关键词）"
    "+ Google Trends（趋势）+ ERP customer-voice（真实商品评论，按商品 SKU 匹配）/ 公开评论页（回退）+ "
    "1688 频道页与 ERP supplier-quotes（供应商报价；Alibaba 平台本期未接入）+ 内置费用规则表（利润）。"
    "搜索量/CPC/预估月销/类目规模/页面完整度均为估算或代理指标并逐项标注；不编造数据。"
)


# ------------------------------------------------------------------ 九步分步渲染
def _cell(value: Any) -> str:
    return "未知" if value is None else str(value)


def _render_research_stage(stage: Any) -> None:
    partial_status = (
        stage.data.get("text_analysis_status")
        if stage.status == "ok" and isinstance(stage.data, dict) else None
    )
    fallback_used = bool(stage.status == "ok" and isinstance(stage.data, dict) and stage.data.get("fallback_used"))
    if partial_status == "degraded":
        badge = "部分接入 · 文本洞察降级"
    elif partial_status == "partial":
        badge = "部分接入 · 摘要/评论未命中词典"
    elif fallback_used:
        badge = "已完成 · 预设扩展词兜底（非实时）"
    else:
        badge = {
            "ok": "已完成", "degraded": "显式降级 · Low 置信度",
            "aborted": "触发终止", "skipped": "提前终止跳过",
        }.get(stage.status, stage.status)
    cache_tag = " · 缓存命中" if stage.cached else ""
    label = f"{STAGE_LABELS.get(stage.stage, stage.stage)} · {badge}{cache_tag}"
    expand_default = (
        stage.status in ("degraded", "aborted")
        or partial_status in ("degraded", "partial")
        or fallback_used
    )
    with st.expander(label, expanded=expand_default):
        if stage.degraded:
            st.warning(f"{stage.missing_reason}（不编造数据，未参与综合评分）")
        if stage.status == "skipped":
            st.caption(stage.missing_reason)
            return
        d = stage.data
        if stage.stage == "market_overview":
            ps = d.get("price_stats") or {}
            rs = d.get("rating_stats") or {}
            cs = d.get("review_stats") or {}
            top_brands = "、".join(f"{b.get('brand')}（{b.get('count')}）" for b in (d.get("top_brands") or [])) or "未知"
            rows = [
                {"指标": "样本数", "值": _cell(d.get("sample_size"))},
                {"指标": "搜索结果总数（约）", "值": _cell(d.get("total_results"))},
                {"指标": "价格均值 / 中位数 / 标准差",
                 "值": f"{_cell(ps.get('mean'))} / {_cell(ps.get('median'))} / {_cell(ps.get('std'))}"},
                {"指标": "价格区间", "值": f"{_cell(ps.get('min'))} ~ {_cell(ps.get('max'))}"},
                {"指标": "评分均值 / 样本", "值": f"{_cell(rs.get('mean'))} / {_cell(rs.get('count'))}"},
                {"指标": "评论数中位数 / 样本", "值": f"{_cell(cs.get('median'))} / {_cell(cs.get('count'))}"},
                {"指标": "品牌数 / Top3 集中度",
                 "值": (f"{_cell(d.get('brand_count'))} / {d.get('brand_concentration')}%"
                        if d.get("brand_concentration") is not None else "未知（无品牌字段）")},
                {"指标": "Top 品牌", "值": top_brands},
                {"指标": "新品数 / 占比（启发式）",
                 "值": f"{_cell(d.get('new_product_count'))} / {_cell(d.get('new_product_ratio'))}%"},
            ]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            st.caption(d.get("brand_note", ""))
            st.caption(d.get("new_product_basis", ""))
            if d.get("total_results_basis"):
                st.caption(d["total_results_basis"])
        elif stage.stage == "trend":
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("趋势方向", str(d.get("direction")))
            c2.metric("前后半段均值变化", f"{d.get('growth')}%" if d.get("growth") is not None else "未知")
            c3.metric("同比增速", f"{d.get('yoy_growth')}%" if d.get("yoy_growth") is not None else "未知")
            c4.metric("峰值月份", ", ".join(str(p.get("label")) for p in (d.get("peak_months") or [])) or "无")
            if d.get("series"):
                import plotly.express as px
                df = pd.DataFrame(d["series"])
                st.plotly_chart(px.line(df, x="date", y="value", title="Google Trends 相对热度"), width="stretch")
            if d.get("formula"):
                st.caption(f"计算依据：{d['formula']}")
            if d.get("note"):
                st.caption(d["note"])
            own = d.get("own_store_trend")
            if own:
                st.markdown("##### ERP 自家经营口径趋势（补充证据，不参与五维评分）")
                o1, o2, o3 = st.columns(3)
                o1.metric("自家销量方向", str(own.get("direction")))
                o2.metric(
                    "前后半段均值变化",
                    f"{own.get('growth')}%" if own.get("growth") is not None else "未知",
                )
                o3.metric("月度点数", str(own.get("months") or "—"))
                matched = own.get("skus_queried") or own.get("matched_skus") or []
                st.caption(
                    f"来源：{own.get('source') or 'ERP 自家销量'}；参与聚合 SKU {len(matched)} 个"
                    + (f"（{'、'.join(str(s) for s in matched[:5])}）" if matched else "")
                    + f"；窗口 {'~'.join(str(w) for w in (own.get('window') or [])) or '—'}"
                )
                if own.get("series"):
                    import plotly.express as px
                    odf = pd.DataFrame(own["series"])
                    st.plotly_chart(
                        px.line(odf, x="date", y="value", title="ERP 自家月度销量（自家经营口径）"),
                        width="stretch",
                    )
                if own.get("formula"):
                    st.caption(f"计算依据：{own['formula']}")
                st.caption(
                    "解读边界：反映本店铺在售同类 SKU 的实际销量走势，属自家经营口径，"
                    "不等同全市场需求趋势；不参与五维加权评分，也不触发趋势下行提前终止。"
                )
        elif stage.stage == "competitor":
            def _bsr_text(row: dict[str, Any]) -> str:
                bsr = row.get("bsr_primary")
                return f"#{bsr.get('rank')} {bsr.get('category')}" if isinstance(bsr, dict) else "未知"

            rows = [
                {"ASIN": _cell(r.get("asin")), "品牌": _cell(r.get("brand")),
                 "标题": _cell(r.get("title")), "价格": _cell(r.get("price")),
                 "评分": _cell(r.get("rating")), "评论数": _cell(r.get("review_count")),
                 "BSR": _bsr_text(r), "预估月销": _cell(r.get("estimated_monthly_sales")),
                 "页面完整度": _cell(r.get("listing_quality_score")),
                 "详情": "已抽样" if r.get("detail_status") == "ok" else "仅搜索卡片"}
                for r in (d.get("competitors") or [])
            ]
            if rows:
                st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            st.caption(
                f"竞品 {d.get('competitor_count')} 个；详情覆盖 {d.get('detail_coverage')}；"
                f"价格区间 {d.get('price_range')}；平均评分 {d.get('avg_rating')}；"
                f"页面完整度均值 {_cell(d.get('listing_quality_avg'))}（满分 100，仅统计已抽样详情行）"
            )
            st.caption("预估月销按 BSR 幂律启发式估算（15000/√BSR），非真实销量；未抽样行页面完整度不评分。")
            st.caption(f"ASIN 列表已传给评论分析（{len(d.get('asins') or [])} 个）")
            price_rows = []
            scatter_rows = []
            for r in d.get("competitors") or []:
                parsed_price = parse_price(r.get("price"))
                if parsed_price is not None:
                    price_rows.append({
                        "竞品": str(r.get("asin") or r.get("title") or "")[:18],
                        "价格 USD": float(parsed_price),
                    })
                    try:
                        rating_val = float(r.get("rating")) if r.get("rating") not in (None, "") else None
                    except (TypeError, ValueError):
                        rating_val = None
                    if rating_val is not None:
                        scatter_rows.append({
                            "竞品": str(r.get("asin") or r.get("title") or "")[:18],
                            "价格 USD": float(parsed_price),
                            "评分": rating_val,
                        })
            if len(price_rows) >= 2:
                st.caption("竞品价格图（USD，搜索卡片/详情页价格）")
                st.bar_chart(pd.DataFrame(price_rows), x="竞品", y="价格 USD", height=260)
            if len(scatter_rows) >= 2:
                import plotly.express as px
                st.caption("竞品评分–价格散点图（USD；观察定价与口碑分布）")
                st.plotly_chart(
                    px.scatter(pd.DataFrame(scatter_rows), x="价格 USD", y="评分", hover_name="竞品",
                               title="竞品价格 vs 评分"),
                    width="stretch",
                )
            own = d.get("own_store_competitors")
            if own and (own.get("competitors") or []):
                st.markdown("##### ERP 自家经营口径 Top 竞品（补充证据，不参与竞争维度评分）")
                own_rows = [
                    {
                        "排名": row.get("rank"),
                        "SKU": _cell(row.get("sku")),
                        "商品": _cell(row.get("name")),
                        "类目": _cell(row.get("category")),
                        "订单数": (
                            int(row["orders"])
                            if isinstance(row.get("orders"), float) and row["orders"].is_integer()
                            else row.get("orders")
                        ),
                        "贡献利润": (
                            f"{row['profit']:.2f} {row.get('currency') or ''}".strip()
                            if isinstance(row.get("profit"), (int, float)) else "—"
                        ),
                        "利润占比%": _cell(row.get("profit_share_pct")),
                        "订单占比%": _cell(row.get("orders_share_pct")),
                    }
                    for row in (own.get("competitors") or [])
                ]
                st.dataframe(pd.DataFrame(own_rows), hide_index=True, width="stretch")
                st.caption(
                    f"来源：{own.get('source') or 'ERP 自家销量/利润'}；"
                    f"进入排名 {own.get('count', 0)} 个 SKU；"
                    f"窗口 {'~'.join(str(w) for w in (own.get('window') or [])) or '—'}"
                )
                st.caption(
                    "解读边界：这是本店铺在售同类 SKU 的实际销量与贡献利润排名（自家经营口径），"
                    "不等同全市场竞争格局；不参与竞争维度加权评分。"
                    "贡献利润未扣广告、头程、税费与管理费用，占比按同币种内计算。"
                )
        elif stage.stage == "review":
            c1, c2, c3 = st.columns(3)
            c1.metric("平均评分", str(d.get("avg_rating") or "未知"))
            sample_count = d.get("collected_review_count") or d.get("review_samples", 0)
            c2.metric("评论样本数", str(sample_count))
            c3.metric("评论总计", str(d.get("review_total") if d.get("review_total") is not None else "未知"))
            text_status = d.get("review_text_status")
            if d.get("collected_review_count"):
                st.success(
                    f"已抓取公开逐条评论 {d.get('collected_review_count')} 条（文本来源：{d.get('text_analysis_basis')}）"
                )
            elif text_status == "blocked":
                st.warning(
                    "逐条公开评论未取得：" + str(d.get("review_fetch_note") or "触发登录/风控拦截或页面无评论")
                    + "；未尝试绕过，以下回退为抽样详情页星级分布 + Amazon Customers say 摘要（非逐条评论口径）。"
                )
            elif d.get("review_fetch_note"):
                st.caption(f"逐条公开评论：{d.get('review_fetch_note')}；文本洞察来自 Customers say 摘要（非逐条评论）。")
            if d.get("text_analysis_basis"):
                st.caption(f"文本口径：{d.get('text_analysis_basis')}")
            dist = d.get("rating_distribution") or {}
            if dist and any("星" in str(k) for k in dist):
                st.caption("星级分布：" + "；".join(f"{k} {v}%" for k, v in dist.items()))
                sentiment = d.get("sentiment") or {}
                if sentiment:
                    s1, s2, s3 = st.columns(3)
                    s1.metric("正面占比", f"{sentiment.get('positive')}%")
                    s2.metric("中性占比", f"{sentiment.get('neutral')}%")
                    s3.metric("负面占比", f"{sentiment.get('negative')}%")
                    st.caption(d.get("sentiment_basis", ""))
                    star_rows = []
                    for k, v in dist.items():
                        if str(k).endswith("星"):
                            try:
                                star_rows.append({"星级": str(k), "占比 %": float(v)})
                            except (TypeError, ValueError):
                                continue
                    if star_rows:
                        st.caption("评论星级分布图（%，按评论数加权）")
                        st.bar_chart(pd.DataFrame(star_rows), x="星级", y="占比 %", height=240)
                    sent_rows = []
                    for label, key in (("正面", "positive"), ("中性", "neutral"), ("负面", "negative")):
                        try:
                            if sentiment.get(key) not in (None, ""):
                                sent_rows.append({"情感": label, "占比 %": float(sentiment[key])})
                        except (TypeError, ValueError):
                            continue
                    if sent_rows:
                        st.caption("评论情感比例图（%，" + ("实际评论星级" if text_status == "ok" else "星级分布代理") + "）")
                        st.bar_chart(pd.DataFrame(sent_rows), x="情感", y="占比 %", height=240)
            elif dist:
                st.caption("评分分布：" + "；".join(f"{k} 星 {v} 个" for k, v in dist.items()))
            st.caption(d.get("rating_distribution_basis", ""))
            if d.get("collected_reviews"):
                st.caption("实际取得的逐条评论样本（节选）")
                st.dataframe(pd.DataFrame([
                    {
                        "ASIN/关联单号": r.get("asin"), "SKU": r.get("sku") or "—",
                        "平台": r.get("platform") or "—",
                        "星级": r.get("rating"), "标题": r.get("title"),
                        "评论摘要": (r.get("text") or "")[:180], "日期": r.get("date"),
                        "已验证购买": "是" if r.get("verified") else ("否" if r.get("verified") is False else "—"),
                    }
                    for r in d.get("collected_reviews") or []
                ]), hide_index=True, width="stretch")
            if d.get("pros"):
                st.caption("高频好评点（词典匹配）：")
                st.dataframe(pd.DataFrame([
                    {"好评点": p.get("label"), "命中关键词": ", ".join(p.get("keywords") or []),
                     "提及数": p.get("mentions")} for p in d.get("pros") or []
                ]), hide_index=True, width="stretch")
            if d.get("pains"):
                st.caption("高频痛点与改进建议：")
                st.dataframe(pd.DataFrame([
                    {"痛点": p.get("label"), "命中关键词": ", ".join(p.get("keywords") or []),
                     "提及数": p.get("mentions"), "改进建议": p.get("improvement")}
                    for p in d.get("pains") or []
                ]), hide_index=True, width="stretch")
            if d.get("review_summaries"):
                with st.expander("Amazon Customers say 评论摘要原文（抽样商品）", expanded=False):
                    for item in d.get("review_summaries") or []:
                        st.write(f"**{item.get('asin')}**：{item.get('text')}")
            if d.get("text_analysis_status") in ("degraded", "partial"):
                st.warning(d.get("text_analysis_missing_reason") or "文本洞察未完整生成")
        elif stage.stage == "category":
            tree_rows: list[dict[str, Any]] = []

            def _walk(node: dict[str, Any], depth: int = 0) -> None:
                tree_rows.append({
                    "层级": str(node.get("level") if node.get("level") is not None else "未知"),
                    "类目": ("　" * depth) + str(node.get("name") or ""),
                    "节点 ID": str(node.get("node_id") or "未知"),
                    "BSR 基准": str(node.get("bsr_baseline")) if node.get("bsr_baseline") is not None else "未知",
                    "类目规模估计": str(node.get("category_size_estimate"))
                    if node.get("category_size_estimate") is not None else "未知",
                })
                for child in node.get("children") or []:
                    _walk(child, depth + 1)

            for root_node in d.get("category_tree") or []:
                _walk(root_node)
            if tree_rows:
                st.dataframe(pd.DataFrame(tree_rows), hide_index=True, width="stretch")
            st.caption(
                f"类目路径：{' › '.join(d.get('path') or []) or '未知'}；BSR 基准 {d.get('bsr_baseline') or '未知'}；"
                f"类目规模代理 {d.get('category_size_estimate') if d.get('category_size_estimate') is not None else '未知'}"
            )
            st.caption(d.get("size_basis", ""))
            st.caption(d.get("note", ""))
        elif stage.stage == "keyword":
            if d.get("fallback_used"):
                st.warning(
                    d.get("fallback_note")
                    or "Amazon 联想词不可获取：当前为预设扩展词兜底（非实时搜索建议），置信度 Low，仅用于方向参考。"
                )
            rows = [
                {"关键词": k.get("keyword"), "词数": k.get("word_count"),
                 "搜索量（估算）": k.get("search_volume"), "竞争度（估算）": k.get("competition_level"),
                 "建议 CPC USD（估算）": k.get("suggested_cpc"), "长尾词": "是" if k.get("is_long_tail") else "否"}
                for k in d.get("keywords") or []
            ]
            if rows:
                st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            groups = d.get("groups") or {}
            st.caption(
                f"核心词 {len(groups.get('core') or [])} 个 / 长尾词 {len(groups.get('long_tail') or [])} 个 / "
                f"低竞争词 {len(groups.get('low_competition') or [])} 个；来源：{d.get('source_note') or 'Amazon Autocomplete'}"
            )
            st.caption(d.get("estimate_note", ""))
        elif stage.stage == "supplier":
            st.caption(
                "平台接入：1688（已接入）｜Alibaba 国际站（本期未接入，FR-011 部分满足，不编造其数据）"
            )
            rows = [
                {"供应商": s.get("name"), "平台": s.get("platform"), "报价 (CNY)": str(s.get("price") or "未展示"),
                 "起订量": str(s.get("min_order_qty")) if s.get("min_order_qty") is not None else "未展示",
                 "回头率 %": str(s.get("repurchase_rate_pct") or "未展示"),
                 "已售": str(s.get("sales_text") or "未展示"), "商品标题": s.get("product_title"),
                 "链接": s.get("link")}
                for s in d.get("suppliers") or []
            ]
            if rows:
                st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            st.caption(
                f"候选 {d.get('supplier_count')} 家（共解析 {d.get('total_fetched')} 条）；"
                f"报价区间 {d.get('price_range')} CNY；中位价 {d.get('median_price')} CNY；"
                f"中位起订量 {d.get('median_moq') if d.get('median_moq') is not None else '未知'}"
            )
            if d.get("filter_note"):
                st.caption(d["filter_note"])
            erp_rows = d.get("erp_quotes") or []
            if erp_rows:
                st.markdown("##### ERP 已登记供应商报价（supplier-quotes，只读）")
                st.dataframe(pd.DataFrame([
                    {
                        "报价单号": q.get("quote_no"), "供应商": q.get("supplier_name") or q.get("supplier_code"),
                        "SKU": q.get("sku"), "商品": q.get("product_name"),
                        "币种": q.get("currency"), "含税单价": q.get("unit_price"),
                        "起订量": q.get("minimum_quantity"), "起订金额": q.get("minimum_amount"),
                        "交期(天)": q.get("lead_days"), "有效期起": q.get("valid_from"),
                        "有效期止": q.get("valid_to"), "状态": q.get("status"),
                        "版本": q.get("version"), "启用": "是" if q.get("enabled") else "否",
                    }
                    for q in erp_rows
                ]), hide_index=True, width="stretch")
                if d.get("erp_quote_note"):
                    st.caption(d["erp_quote_note"])
                status_counts = d.get("erp_quote_status_counts") or {}
                if status_counts:
                    st.caption(
                        "ERP 报价状态："
                        + "、".join(f"{k} {v} 条" for k, v in sorted(status_counts.items()))
                        + f"（有效 effective {d.get('erp_quote_effective_count', 0)} 条；"
                        "过期/停用报价保留列示，不应直接用于下单）"
                    )
                if d.get("erp_filter_note"):
                    st.caption(d["erp_filter_note"])
                if d.get("currency_note"):
                    st.caption(d["currency_note"])
                st.caption("ERP 报价保留原币种与有效版本；不替代 1688 询价、样品与资质审核。")
            elif d.get("erp_quote_note") or d.get("erp_quote_error"):
                st.caption(d.get("erp_quote_note") or d.get("erp_quote_error"))
            if d.get("empty_after_filter_note"):
                st.warning(d["empty_after_filter_note"])
            st.caption(d.get("field_gaps", ""))
            st.caption(d.get("note", ""))
        elif stage.stage == "profit":
            rows = [{"项目": k, "值": str(v)} for k, v in d.items() if k != "assumptions"]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            if d.get("assumptions"):
                a = d["assumptions"]
                st.caption(
                    f"测算假设：售价 ${a.get('price_usd')}、成本 ${a.get('unit_cost_usd')}、"
                    f"FBA 档位 {a.get('size_tier')}、头程 ${a.get('freight_usd')}、"
                    f"关税 {a.get('tariff_rate_pct')}%、佣金 {a.get('commission_rate_pct')}%、"
                    f"仓储 ${a.get('storage_usd')}（内置规则表，非平台实时费率）"
                )
            if d.get("below_target"):
                st.error(f'利润率 {d.get("margin_pct")}% 低于目标 {d.get("target_margin_pct")}%，提前终止')
        elif stage.stage == "score":
            if d.get("coverage_limited"):
                st.warning(d.get("rating_note") or "覆盖维度不足，评分仅供参考，需补齐数据后复评")
            c1, c2, c3 = st.columns(3)
            c1.metric("综合总分", d.get("total_score") or "未知")
            c2.metric("等级 / 建议", f"{d.get('grade')} / {d.get('action_label') or d.get('action')}")
            c3.metric("覆盖维度", f"{d.get('covered_dimensions')}/{d.get('total_dimensions')}")
            if d.get("decision_summary"):
                st.caption(d["decision_summary"])
            st.caption(d.get("coverage_note", ""))
            if d.get("missing_dimensions"):
                st.caption(f"缺失维度：{', '.join(d['missing_dimensions'])}")
            reasons = d.get("dimension_reasons") or {}
            wrows = [
                {"维度": DIMENSION_LABELS.get(k, k) if k in DIMENSION_LABELS else k,
                 "权重": v, "得分": (d.get("dimension_scores") or {}).get(k),
                 "评分理由": reasons.get(k) or "—"}
                for k, v in d.get("weights", {}).items()
            ]
            st.dataframe(pd.DataFrame(wrows), hide_index=True, width="stretch")
            dim_rows = []
            for k, v in (d.get("dimension_scores") or {}).items():
                try:
                    if v is not None:
                        dim_rows.append({"维度": DIMENSION_LABELS.get(k, k), "得分": float(v)})
                except (TypeError, ValueError):
                    continue
            if dim_rows:
                st.caption("五维得分图（缺失维度不计入，不按 0 分展示）")
                st.bar_chart(pd.DataFrame(dim_rows), x="维度", y="得分", height=240)
        elif stage.degraded:
            st.caption(f"输出空结构：{list(d.keys())}")
        else:
            st.json(d, expanded=False)


# ------------------------------------------------------------------ 页签 1：九步选品调研
def _apply_reference_params(services: dict[str, Any]) -> None:
    """按钮回调：按当前关键词/站点实时采集参考售价与成本并回填表单（失败不覆盖原值）。"""
    keyword = str(st.session_state.get("pr-keyword") or "").strip()
    marketplace = str(st.session_state.get("pr-market") or "US")
    if not keyword:
        st.session_state["pr-ref"] = {"error": "请先填写品类关键词", "keyword": ""}
        return
    try:
        ref = suggest_reference_params(services["research_agent"], keyword, marketplace)
    except Exception as exc:  # noqa: BLE001
        st.session_state["pr-ref"] = {"error": f"{type(exc).__name__}: {exc}", "keyword": keyword}
        return
    if ref.get("price_usd"):
        st.session_state["pr-price"] = float(ref["price_usd"])
    if ref.get("unit_cost_usd"):
        st.session_state["pr-cost"] = float(ref["unit_cost_usd"])
    st.session_state["pr-ref"] = ref


def _fill_pipeline_example() -> None:
    st.session_state["pr-keyword"] = "pet water fountain"
    st.session_state["pr-market"] = "US"
    st.session_state["pr-tf"] = "12m"


def _render_reference_note(current_keyword: str) -> None:
    ref = st.session_state.get("pr-ref")
    if not ref:
        return
    ref_keyword = str(ref.get("keyword") or "")
    if ref_keyword and ref_keyword != current_keyword:
        st.warning(
            f"上方售价/成本来自关键词「{ref_keyword}」，当前关键词已改为「{current_keyword}」；"
            "请重新点击「按品类获取参考参数」或手动修改。"
        )
        return
    if ref.get("error"):
        st.warning(f"参考参数获取失败：{ref['error']}（原售价/成本保持不变）")
        return
    pb, cb = ref.get("price_basis") or {}, ref.get("cost_basis") or {}
    lines = []
    if ref.get("price_usd"):
        lines.append(
            f"- 参考售价 **${ref['price_usd']}**：Amazon 搜索 {pb.get('sample_size')} 条价格中位数"
            f"（区间 ${pb.get('min_usd')}~${pb.get('max_usd')}）"
        )
    if ref.get("unit_cost_usd"):
        lines.append(
            f"- 参考成本 **${ref['unit_cost_usd']}**：1688 {cb.get('supplier_count')} 家报价中位数"
            f" ¥{cb.get('median_cny')} ÷ 汇率 {cb.get('fx_cny_per_usd')}（{cb.get('excludes')}）"
        )
    sample_titles = (cb.get("sample_titles") or [])[:3]
    if sample_titles:
        lines.append("- 1688 样例标题：" + " / ".join(sample_titles))
    if lines:
        st.success(f"已按品类「{ref_keyword}」回填参考参数（可手动修改）：\n" + "\n".join(lines))
    for warning in ref.get("warnings") or []:
        st.warning(f"未获取项：{warning}")
    st.caption("参考值来自实时采集样本，非平台官方建议价；请按商品实际调整档位与目标利润率。")


def _progress_frame(states: dict[str, str], details: dict[str, str]) -> pd.DataFrame:
    return pd.DataFrame([
        {
            "步骤": f"{i}. {STAGE_LABELS.get(k, k)}",
            "状态": _PROGRESS_ICONS.get(states.get(k, "pending"), states.get(k, "pending")),
            "说明": details.get(k, ""),
        }
        for i, k in enumerate(STAGES, 1)
    ])


def _render_research_pipeline_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.caption(
        "市场概览 → 趋势 → 类目 → 竞品 → 评论 → 关键词 → 利润 → 供应商 → 综合评分；"
        "趋势下行或利润率低于目标线时提前终止，阶段数据失败显式降级。"
    )

    c1, c2, c3 = st.columns(3)
    with c1:
        keyword = st.text_input("品类关键词", key="pr-keyword", value="pet water fountain",
                                help="如 pet water fountain / 宠物饮水机；中文关键词也会用于 Amazon 搜索与 1688 寻源")
    market_options = ["US", "UK", "DE", "JP", "CA"]
    default_market = settings.default_site if settings.default_site in market_options else "US"
    with c2:
        marketplace = st.selectbox(
            "目标站点", options=market_options, index=market_options.index(default_market), key="pr-market"
        )
    with c3:
        timeframe = st.selectbox("趋势时间范围", options=["3m", "6m", "12m", "5y"], index=2, key="pr-tf")

    b1, b2, _ = st.columns([1.3, 1.3, 1.4])
    b1.button(
        "填入示例（宠物饮水机 US）",
        key="pr-fill-example",
        on_click=_fill_pipeline_example,
        help="填入文档示例关键词与站点，不改变售价/成本与高级参数",
    )
    b2.button(
        "按品类取参考售价/成本",
        key="pr-suggest",
        on_click=_apply_reference_params,
        args=(services,),
        disabled=not bool(keyword.strip()),
        help="按当前关键词实时采集 Amazon 价格中位数与 1688 报价中位数，回填下方售价/成本；默认值仅为演示口径",
    )
    _render_reference_note(keyword.strip())

    c4, c5, c6, c7 = st.columns(4)
    with c4:
        price_usd = st.number_input("售价 (USD)", key="pr-price", value=29.99, min_value=0.01, step=1.0, format="%.2f")
    with c5:
        unit_cost_usd = st.number_input("成本 (USD)", key="pr-cost", value=8.50, min_value=0.0, step=0.5, format="%.2f")
    with c6:
        try:
            default_margin = float(settings.default_target_margin_pct)
        except (TypeError, ValueError):
            default_margin = 25.0
        target_margin = st.number_input(
            "目标利润率 (%)", key="pr-target", value=default_margin, min_value=0.0, step=5.0
        )
    with c7:
        size_tier = st.selectbox(
            "FBA 尺寸档位",
            options=list(FBA_FEE_BY_TIER.keys()), key="pr-tier",
            help="按商品实际尺寸重量选择，规则表查费率",
        )

    with st.expander("高级参数（采集抽样 / 逐条评论 / 1688 过滤 / 缓存）", expanded=False):
        c8, c9, c10 = st.columns(3)
        with c8:
            limit = st.number_input("采集商品条数", key="pr-limit", value=20, min_value=1, max_value=50, step=5)
        with c9:
            detail_limit = st.number_input("详情抽样数（BSR/评论/类目）", key="pr-detail", value=3, min_value=1, max_value=5, step=1)
        with c10:
            max_reviews = st.number_input(
                "每个 ASIN 逐条评论抽样条数（0=不尝试）", key="pr-maxreviews", value=5, min_value=0, max_value=20, step=1
            )
        c11, c12, c13 = st.columns(3)
        with c11:
            refresh = st.checkbox("刷新 6 小时缓存", key="pr-refresh", value=False)
        with c12:
            max_price_cny = st.number_input("1688 报价上限 (CNY，0=不限)", key="pr-maxprice", value=0.0, min_value=0.0, step=5.0)
        with c13:
            max_moq = st.number_input("1688 最大起订量 (0=不限)", key="pr-maxmoq", value=0, min_value=0, step=10)

    progress_box = st.empty()
    if st.button("运行九步选品调研", key="pr-run"):
        with st.spinner("正在按九步流程采集与计算（外网抓取约 30~90 秒，6 小时内重复查询走缓存）..."):
            try:
                req = ResearchRequest(
                    keyword=keyword.strip(), marketplace=marketplace, timeframe=timeframe,
                    price_usd=str(price_usd), unit_cost_usd=str(unit_cost_usd),
                    target_margin_pct=str(target_margin), size_tier=size_tier,
                    limit=int(limit), refresh_cache=refresh, detail_limit=int(detail_limit),
                    max_reviews=int(max_reviews),
                    supplier_max_price_cny=(str(max_price_cny) if max_price_cny > 0 else None),
                    supplier_max_moq=(int(max_moq) if max_moq > 0 else None),
                )
                states = {stage_key: "pending" for stage_key in STAGES}
                details: dict[str, str] = {}
                progress_box.dataframe(_progress_frame(states, details), hide_index=True, width="stretch")

                def _apply_event(ev: dict[str, Any]) -> None:
                    key = str(ev.get("stage") or "")
                    if key not in states:
                        return
                    states[key] = str(ev.get("state") or "pending")
                    details[key] = str(ev.get("detail") or "")
                    progress_box.dataframe(_progress_frame(states, details), hide_index=True, width="stretch")

                agent = services["research_agent"]
                run = None
                if hasattr(agent, "stream_run"):
                    for ev in agent.stream_run(req):  # FR-017：逐阶段实时刷新步骤条
                        if ev.get("type") == "stage":
                            _apply_event(ev)
                        elif ev.get("type") == "result":
                            run = ev.get("run")
                else:  # pragma: no cover - 兼容旧版 Agent 的同步回调
                    run = agent.run(req, on_event=_apply_event)
                st.session_state["pr_run"] = run
                st.session_state["pr_run_meta"] = {
                    "keyword": keyword.strip(), "marketplace": marketplace, "timeframe": timeframe,
                    "price_usd": f"{price_usd:.2f}", "unit_cost_usd": f"{unit_cost_usd:.2f}",
                    "target_margin_pct": f"{target_margin:g}", "size_tier": size_tier,
                    "limit": int(limit), "detail_limit": int(detail_limit), "max_reviews": int(max_reviews),
                    "supplier_max_price_cny": (str(max_price_cny) if max_price_cny > 0 else None),
                    "supplier_max_moq": (int(max_moq) if max_moq > 0 else None),
                }
                progress_box.empty()
            except Exception as exc:  # noqa: BLE001
                progress_box.empty()
                st.error(f"{type(exc).__name__}: {exc}")

    run = st.session_state.get("pr_run")
    if run is None:
        return

    st.divider()
    st.subheader("执行结果")
    meta = st.session_state.get("pr_run_meta") or {}
    if meta:
        st.caption(
            f"关键词「{meta.get('keyword')}」｜{meta.get('marketplace')}｜{meta.get('timeframe')}｜"
            f"售价 ${meta.get('price_usd')}｜成本 ${meta.get('unit_cost_usd')}｜目标利润率 {meta.get('target_margin_pct')}%｜"
            f"FBA {meta.get('size_tier')}"
            + (f"｜1688 报价上限 ¥{meta.get('supplier_max_price_cny')}" if meta.get("supplier_max_price_cny") else "")
            + (f"｜1688 起订量上限 {meta.get('supplier_max_moq')}" if meta.get("supplier_max_moq") else "")
            + f"｜采集 {meta.get('limit')} 条 / 详情 {meta.get('detail_limit')} / 评论 {meta.get('max_reviews')} 条"
        )
    degraded_count = sum(1 for s in run.stages if getattr(s, "degraded", False))
    score_stage = run.stage("score")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("流程状态", run.status)
    c2.metric("显式降级步骤", f"{degraded_count}/9")
    c3.metric(
        "综合总分",
        ((score_stage.data.get("total_score") or "未评分") + f" · {score_stage.data.get('grade')} 级")
        if score_stage and score_stage.data.get("total_score") else "未评分",
    )
    c4.metric("缓存命中", len(run.cache_hits))
    if score_stage is not None and score_stage.data.get("coverage_limited"):
        st.warning(
            "外部数据源受限，多数维度未取得数据（如 Amazon 触发风控验证码、Google Trends 不可达或 1688 无结果）；"
            + str(score_stage.data.get("rating_note") or "评分仅供参考，请补齐数据后复评")
        )
    if run.aborted_reason:
        st.warning(f"提前终止：{run.aborted_reason}")
    if run.cache_hits:
        st.caption(f"缓存命中：{', '.join(run.cache_hits)}（TTL 6 小时）")
    partials = [
        STAGE_LABELS.get(s.stage, s.stage) for s in run.stages
        if s.status == "ok" and isinstance(s.data, dict)
        and (s.data.get("text_analysis_status") in ("degraded", "partial") or s.data.get("fallback_used"))
    ]
    if partials:
        st.caption(f"部分接入 / 兜底口径：{', '.join(partials)}")

    step_rows = [
        {"步骤": f"{i}. {STAGE_LABELS.get(s.stage, s.stage)}", "状态": _STATUS_MAP.get(s.status, s.status),
         "置信度": s.confidence, "来源": s.source, "缓存": "是" if s.cached else "否",
         "说明": s.missing_reason or ""}
        for i, s in enumerate(run.stages, 1)
    ]
    with st.expander("九步执行状态（完成仅表示阶段已执行，不必然表示数据充分）", expanded=False):
        st.dataframe(pd.DataFrame(step_rows), hide_index=True, width="stretch")
    st.markdown("##### 分步详情")
    for stage in run.stages:
        _render_research_stage(stage)

    with st.expander("结论与证据表（来源 / 证据 / 置信度 / 数据更新时间）", expanded=False):
        st.dataframe(pd.DataFrame(run.evidence_table), hide_index=True, width="stretch")
    with st.expander("Markdown 调研报告", expanded=False):
        st.markdown(run.report_markdown)
        d1, d2 = st.columns(2)
        with d1:
            st.download_button("下载报告 (.md)", data=run.report_markdown.encode("utf-8"),
                               file_name=f"选品调研报告_{run.keyword}.md", mime="text/markdown",
                               key="pr-download-md")
        with d2:
            export_payload = {
                "run_id": run.run_id,
                "keyword": run.keyword,
                "marketplace": run.marketplace,
                "status": run.status,
                "aborted_reason": run.aborted_reason,
                "created_at": run.created_at,
                "skipped_stages": list(run.skipped_stages),
                "cache_hits": list(run.cache_hits),
                "request": meta,
                "stages": [
                    {
                        "stage": s.stage,
                        "status": s.status,
                        "degraded": bool(getattr(s, "degraded", False)),
                        "confidence": s.confidence,
                        "source": s.source,
                        "cached": s.cached,
                        "missing_reason": s.missing_reason,
                        "data": s.data,
                    }
                    for s in run.stages
                ],
                "evidence_table": run.evidence_table,
            }
            st.download_button(
                "下载结构化结果 (.json)",
                data=json.dumps(export_payload, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
                file_name=f"选品调研结果_{run.keyword}_{run.run_id}.json",
                mime="application/json",
                key="pr-download-json",
            )


# ------------------------------------------------------------------ 页签 2：智能助手
def _summarize_routed(resp: Any) -> str:
    if resp.route == "full_pipeline" and resp.run is not None:
        return f"{resp.run.status}｜{len(resp.run.stages)}/9 阶段｜缓存命中 {len(resp.run.cache_hits)}"
    if resp.route == "tool" and resp.stage is not None:
        return f"{resp.stage.status}｜置信度 {resp.stage.confidence}｜缓存 {'是' if resp.stage.cached else '否'}"
    return resp.message or resp.route_label


def _run_chat_turn(services: dict[str, Any], text: str) -> None:
    try:
        resp = services["research_router"].handle(text)
    except Exception as exc:  # noqa: BLE001
        st.session_state["pr_chat_error"] = f"{type(exc).__name__}: {exc}"
        return
    st.session_state["pr_chat_error"] = None
    st.session_state["pr_chat_last"] = {"resp": resp, "input": text}
    history = list(st.session_state.get("pr_chat_history") or [])
    history.append({
        "input": text,
        "intent": resp.intent_label,
        "route": resp.route_label,
        "status": resp.status,
        "summary": _summarize_routed(resp),
    })
    st.session_state["pr_chat_history"] = history[-20:]
    if resp.run is not None:
        st.session_state["pr_run"] = resp.run
        st.session_state["pr_run_meta"] = {
            "keyword": resp.run.keyword, "marketplace": resp.run.marketplace,
            "source": "智能助手（完整调研）",
        }


def _fill_chat_preset(options: dict[str, str], label: str) -> None:
    st.session_state["pr-chat-input"] = options.get(label, "")


def _render_research_chat_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    llm_state = "已配置" if settings.llm_credentials_ready() else "未配置（问答走内置知识库）"
    st.caption(
        f"自然语言发起：规则优先识别 11 类意图 → 完整调研 / 单工具 / 通用问答；"
        f"LLM {settings.resolved_llm_provider}（{llm_state}），默认站点 {settings.default_site}"
    )

    with st.expander("意图与口径说明（11 类意图）", expanded=False):
        st.caption(
            "完整调研走九步 Pipeline（结果同步到「九步选品调研」页签）；单工具只执行对应阶段并复用 6 小时缓存；"
            "无法识别或单工具失败降级为通用问答。利润测算支持人民币成本（按 7.1 汇率折算 USD）；"
            "供应商寻源支持「采购单价不超过 X 元人民币」「起订量不超过 N 件」条件解析。"
            "CLI：python -m src.interface.cli"
        )
        st.dataframe(pd.DataFrame([
            {"意图": INTENT_LABELS[k], "key": k, "说明": v}
            for k, v in INTENT_DESCRIPTIONS.items()
        ]), hide_index=True, width="stretch")

    preset_options = {
        f"{item['index']}. {item['label']}｜{item['question'][:70]}": item["question"]
        for item in SIMULATED_QUESTIONS
    }
    pc1, pc2 = st.columns([5, 1])
    with pc1:
        selected_label = st.selectbox(
            "示例问题（11 个）",
            options=list(preset_options), key="pr-chat-preset",
        )
    with pc2:
        st.write("")
        st.button(
            "填入问题", key="pr-chat-fill", on_click=_fill_chat_preset,
            args=(preset_options, selected_label), help="把示例问题填入下方输入框，再点击「发送并路由」",
        )

    text = st.text_area(
        "输入选品问题或指令",
        key="pr-chat-input",
        height=90,
        placeholder=(
            "例：我想在亚马逊美国站卖宠物饮水机，请做一次完整的选品调研，看看还有没有市场机会，值不值得做？"
            "／宠物饮水机采购成本为 40 元人民币，在亚马逊美国站售价 29.99 美元，净利润是多少？"
        ),
    )
    c1, c2 = st.columns(2)
    if c1.button("发送并路由", key="pr-chat-run"):
        if not (text or "").strip():
            st.warning("请输入问题或指令。")
        else:
            with st.spinner("正在识别意图并路由执行..."):
                _run_chat_turn(services, text.strip())
            last_resp = (st.session_state.get("pr_chat_last") or {}).get("resp")
            if last_resp is not None and last_resp.run is not None:
                st.rerun()
    if c2.button("清空会话", key="pr-chat-clear"):
        for key in ("pr_chat_last", "pr_chat_history", "pr_chat_error"):
            st.session_state.pop(key, None)

    if st.session_state.get("pr_chat_error"):
        st.error(f"执行失败：{st.session_state['pr_chat_error']}")

    last = st.session_state.get("pr_chat_last")
    if last:
        resp = last["resp"]
        st.divider()
        st.markdown(
            f"**意图**：{resp.intent_label}（`{resp.intent}`，{resp.intent_method}）｜"
            f"**关键词**：{resp.keyword or '—'}｜**站点**：{resp.marketplace}｜**路由**：{resp.route_label}"
        )
        extra_text = f"判定依据：{resp.intent_reason}"
        if resp.additional_params:
            extra_text = (
                f"附加参数（原始抽取）：{json.dumps(resp.additional_params, ensure_ascii=False)}；" + extra_text
            )
        st.caption(extra_text)
        if getattr(resp, "effective_params", None):
            st.caption(f"实际生效参数：{json.dumps(resp.effective_params, ensure_ascii=False)}")
        if resp.message:
            if resp.status == "degraded":
                st.warning(resp.message)
            else:
                st.caption(resp.message)
        if resp.route == "full_pipeline" and resp.run is not None:
            run = resp.run
            c1, c2, c3 = st.columns(3)
            c1.metric("流程状态", run.status)
            c2.metric("显式降级步骤", f"{sum(1 for s in run.stages if getattr(s, 'degraded', False))}/9")
            c3.metric("缓存命中", len(run.cache_hits))
            _score = run.stage("score")
            if _score is not None and _score.data.get("coverage_limited"):
                st.warning(
                    "外部数据源受限，多数维度未取得数据（如 Amazon 触发风控验证码、Google Trends 不可达或 1688 无结果）；"
                    + str(_score.data.get("rating_note") or "评分仅供参考，请补齐数据后复评")
                )
            st.info("九步结果、证据表与报告已同步到「九步选品调研」页签；下方可展开查看 Markdown 报告。")
            with st.expander("Markdown 调研报告（同步自九步调研）", expanded=False):
                st.markdown(run.report_markdown)
        elif resp.route == "tool" and resp.stage is not None:
            st.markdown(f"#### 单工具结果：{STAGE_LABELS.get(resp.stage.stage, resp.stage.stage)}")
            _render_research_stage(resp.stage)
        elif resp.route == "qna":
            if resp.failed_stage is not None and resp.failed_stage.degraded:
                with st.expander("失败的单工具诊断（未采用，不编造数据）", expanded=False):
                    st.caption(resp.failed_stage.missing_reason or resp.failed_stage.status)
            st.markdown(resp.answer or "")
            st.caption(f"回答来源：{resp.answer_source_label}")

    history = st.session_state.get("pr_chat_history") or []
    if history:
        with st.expander(f"会话记录（{len(history)} 条，最近 20 条）", expanded=False):
            st.dataframe(
                pd.DataFrame([
                    {"输入": h["input"], "意图": h["intent"], "路由": h["route"], "结果": h["summary"]}
                    for h in history
                ]),
                hide_index=True, width="stretch",
            )


# ------------------------------------------------------------------ 页面入口
def render_product_research_page(services: dict[str, Any], spec: dict[str, Any] | None = None) -> None:
    spec = spec or {}
    st.header(_PAGE_TITLE)
    st.caption(
        "输入品类关键词跑九步调研并输出报告；或到「智能助手」用自然语言发起。"
        "只读抓取，估算指标逐项标注，渠道不可用即显式降级。"
    )
    with st.expander("口径与数据源说明", expanded=False):
        if spec.get("goal"):
            st.write(spec["goal"])
        if spec.get("note"):
            st.caption(spec["note"])
        st.caption(_DATA_SOURCE_CAPTION)
    tab_pipeline, tab_chat = st.tabs(["九步选品调研", "智能助手"])
    with tab_pipeline:
        _render_research_pipeline_tab(services)
    with tab_chat:
        _render_research_chat_tab(services)


__all__ = ["render_product_research_page"]
