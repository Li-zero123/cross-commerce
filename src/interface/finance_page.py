"""财务对账 Agent 页面（Streamlit）：按规格 §7.3 三场景 + FR-042~056 重建。

- ERP 为主（只读 GET：`docs/03_profit_recon_erp_mapping.md` / `docs/04_finance_recon_design.md`），
  课堂/规格基准并列演示（1000−50−100、1400 CNY ÷ 7、+50 敏感性），两者显式口径隔离、不混算；
- 页签：口径与扣费范围 / 利润桥与亏损拆解 / 结算对账与差异定位 / 敏感性与多 SKU 决策 / 月末回刷与历史；
- 确定性计算：`rules/finance_profit.py`、`rules/settlement_recon.py`、`rules/finance_scenarios.py`、`rules/profit.py`；
- 编排：`agents/finance.py`（只读 + 本地运行记录；不写 ERP、不发起争议、不改账务、不改退款）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from src.agents.finance import (  # noqa: E402
    FinanceAgent,
    ProfitAnalysis,
    ReconAnalysis,
    RefreshDelta,
    generate_finance_explanation,
    invoice_check_label,
    order_status_label,
    profit_facts_summary,
    recon_facts_summary,
    refund_check_label,
)
from src.agents.finance_inputs import (  # noqa: E402
    DEMO_DATE_FROM,
    DEMO_DATE_TO,
    DEMO_SKU,
    ERP_DEFAULT_DATE_FROM,
    ERP_DEFAULT_DATE_TO,
    ERP_DEFAULT_SKU,
    ERP_MAX_ORDERS_DEFAULT,
    ERP_MAX_ORDERS_LIMIT,
    FinanceInputs,
    build_demo_finance_inputs,
    build_erp_finance_inputs,
    query_payable_preview,
)
from src.domain.errors import ERPAuthError, ERPTransportError  # noqa: E402
from src.logging_utils import scrub  # noqa: E402
from src.rules.finance_profit import (  # noqa: E402
    CALIBER_DEFINITIONS,
    CALIBER_VERSION,
    build_classroom_fee_scope,
)
from src.rules.finance_scenarios import (  # noqa: E402
    REFUND_TYPES,
    ClassroomProfitResult,
    FeeDisputeEvidence,
    RefundCostReversal,
    reconcile_classroom,
)
from src.rules.profit import (  # noqa: E402
    FX_DIRECTION,
    SkuContribution,
    build_profit_bridge,
)

SOURCE_DEMO = "演示金样"
SOURCE_ERP = "真实 ERP（只读）"

FINANCE_GOAL = "核口径、拆利润、对差异：只读分析，ERP 线上口径与课堂口径隔离不混算。"
FINANCE_NOTE = (
    "覆盖口径与扣费范围、SKU 利润桥、结算对账、敏感性与多 SKU 合计、月末回刷历史；"
    "不写 ERP、不发起争议、不改动账务与退款，对账不等于银行到账核对。"
)


def _fmt(value: Any, unknown: str = "未知") -> str:
    if value is None:
        return unknown
    return str(value)


def _fmt_pct(value: Any) -> str:
    return "null" if value is None else f"{value}%"


def _join(values: Any, sep: str = "、") -> str:
    items = [str(v) for v in (values or ()) if v not in (None, "")]
    return sep.join(items) if items else "—"


def _scrub_error(exc: Exception, settings: Any) -> str:
    return scrub(f"{type(exc).__name__}: {exc}", secrets=(settings.erp_app_secret, settings.llm_api_key))


def _error_hint(exc: Exception) -> str | None:
    if isinstance(exc, ERPAuthError):
        return "请检查 ERP_APP_ID / ERP_APP_SECRET 是否正确（凭据只从环境变量读取）。"
    if isinstance(exc, ERPTransportError):
        return "请检查网络连通性；测试环境模拟 ERP 为自签名证书，需 ERP_VERIFY_SSL=false。"
    return None


def _parse_sns(text: str) -> tuple[str, ...]:
    parts = [p.strip() for p in re.split(r"[,，;；\s]+", text or "") if p.strip()]
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return tuple(seen)


def _parse_decimal_list(text: str) -> tuple[str, ...]:
    parts = [p.strip() for p in re.split(r"[,，;；\s]+", text or "") if p.strip()]
    return tuple(parts)


def _state_number(label: str, *, key: str, default: float, **kwargs: Any) -> Any:
    """一键填充按钮写入 session_state 后避免重复传 value 触发 Streamlit 警告。"""
    if key in st.session_state:
        return st.number_input(label, key=key, **kwargs)
    return st.number_input(label, key=key, value=default, **kwargs)


def _state_text(label: str, *, key: str, default: str = "", **kwargs: Any) -> Any:
    if key in st.session_state:
        return st.text_input(label, key=key, **kwargs)
    return st.text_input(label, key=key, value=default, **kwargs)


def _finance_export_payload(services: dict[str, Any], kind: str, run_id: str) -> dict[str, Any]:
    """导出统一取持久化运行记录（含口径版本 / 摘要 / 来源）；找不到时回退最小摘要。"""
    try:
        for rec in services["finance_agent"].history(kind):
            if str(rec.get("run_id")) == str(run_id):
                return rec
    except Exception:  # noqa: BLE001 - 导出为辅助能力，不阻断页面
        pass
    return {"run_id": run_id, "kind": kind, "note": "未找到持久化记录，仅导出运行标识"}


def _download_json_button(
    services: dict[str, Any], *, kind: str, run_id: str, label: str, key: str
) -> None:
    payload = _finance_export_payload(services, kind, run_id)
    st.download_button(
        label,
        data=json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        file_name=f"finance_{kind}_{run_id}.json",
        mime="application/json",
        key=key,
    )


def _load_inputs(
    services: dict[str, Any],
    *,
    source: str,
    sku: str,
    date_from: Any,
    date_to: Any,
    max_orders: int,
    extra_text: str,
) -> FinanceInputs:
    if source == SOURCE_DEMO:
        return build_demo_finance_inputs()
    return build_erp_finance_inputs(
        services["adapter"],
        sku=(sku or "").strip() or None,
        date_from=date_from,
        date_to=date_to,
        max_orders=int(max_orders),
        extra_order_sns=_parse_sns(extra_text),
    )


def _render_waterfall_chart(summary: Any) -> None:
    """§7.3.1 利润桥瀑布图（从标价销售逐项拆解到贡献利润）。"""
    try:
        import plotly.graph_objects as go  # noqa: PLC0415

        labels = ["标价(gross)", "− 退款", "− 费用(合并)", "− 商品成本(USD)", "= 贡献利润(广告前)"]
        values = [float(summary.gross or 0), -float(summary.refund or 0), -float(summary.fee or 0),
                  -float(summary.cogs_usd or 0), float(summary.contribution_profit or 0)]
        fig = go.Figure(go.Bar(
            x=labels, y=values,
            text=[f"{v:+.2f}" if i in (1, 2, 3) else f"{v:.2f}" for i, v in enumerate(values)],
            textposition="outside",
            marker_color=["#3b82f6", "#ef4444", "#f59e0b", "#8b5cf6", "#10b981"],
        ))
        fig.update_layout(
            title="利润桥拆解（标价 → 贡献利润；广告前口径）",
            yaxis_title=f"金额（{summary.currency}）", height=340, margin=dict(t=48, b=20),
        )
        st.plotly_chart(fig, width="stretch")
    except Exception:  # noqa: BLE001 - 图表为辅助展示，不阻断结果
        st.caption("图表暂不可用，详见下方利润桥明细表。")


def _render_sensitivity_chart(rows: Any, delta: Any) -> None:
    try:
        import plotly.graph_objects as go  # noqa: PLC0415

        labels = [r.label for r in rows]
        fig = go.Figure()
        fig.add_trace(go.Bar(name="变动前贡献利润", x=labels, y=[float(r.before_contribution) for r in rows], marker_color="#3b82f6"))
        fig.add_trace(go.Bar(name=f"单因素 +{delta} 后", x=labels, y=[float(r.after_contribution) for r in rows], marker_color="#ef4444"))
        fig.update_layout(barmode="group", title=f"单因素敏感性对比（+{delta}；其余输入不变）", yaxis_title="贡献利润", height=320, margin=dict(t=48, b=20))
        st.plotly_chart(fig, width="stretch")
    except Exception:  # noqa: BLE001
        st.caption("图表暂不可用，详见敏感性表。")


# ------------------------------------------------------------------ 通用渲染
def _render_refresh_delta(delta: RefreshDelta) -> None:
    state = "存在变化" if delta.changed else "各项一致"
    st.info(
        f"月末回刷对比（与上一版 {delta.previous_run_id} · 观察时间 {delta.previous_observed_at}）：{state}；"
        "旧结论仍保留在历史记录中，未被覆盖（FR-054）。"
    )
    st.dataframe(
        pd.DataFrame([
            {"指标": label, "上一版": before, "本次": after, "变化": delta_text or "—"}
            for label, before, after, delta_text in delta.metric_deltas
        ]),
        hide_index=True, width="stretch",
    )
    for note in delta.notes:
        st.caption(note)


def _render_llm_controls(services: dict[str, Any], *, kind: str, deterministic: str, facts_summary: str) -> None:
    button_key = f"fin-{kind}-llm"
    state_key = f"fin_{kind}_llm_result"
    if st.button("生成通俗解释（LLM 可用时；输出经无证据因果词护栏，不参与计算）", key=button_key):
        result = generate_finance_explanation(
            services.get("research_llm"), deterministic=deterministic, facts_summary=facts_summary,
        )
        st.session_state[state_key] = result
    result = st.session_state.get(state_key)
    if result is None:
        st.caption("解释模式：离线确定性解释（未调用 LLM 时数字与文案均来自确定性规则）")
        return
    mode_label = {
        "deterministic": "离线确定性解释（LLM 未配置/不可用，已回退，数字不变）",
        "llm_guarded": "真实 LLM 改写（已通过无证据因果词护栏；数字未变）",
        "llm_failed_fallback": "LLM 调用失败已回退确定性解释（不编造）",
    }.get(result.mode, result.mode)
    st.caption(f"解释模式：{mode_label}" + (f" · {result.note}" if result.note else ""))
    if result.mode == "llm_guarded":
        st.text(result.text)
        if result.replaced:
            st.warning("已替换无证据因果表述：" + "、".join(result.replaced))


# ------------------------------------------------------------------ Tab 1：口径与扣费范围
def _render_caliber_tab() -> None:
    st.markdown("#### 四类口径")
    st.dataframe(
        pd.DataFrame([
            {"口径": d.name, "定义": d.definition, "证据来源": d.evidence_source, "使用边界": d.boundary}
            for d in CALIBER_DEFINITIONS
        ]),
        hide_index=True, width="stretch",
    )
    st.caption(f"口径版本 {CALIBER_VERSION} · 未知项不按 0 · 所有「利润」均附扣费范围表。")

    with st.expander("ERP 线上口径 vs 课堂口径（严格隔离，不混算）", expanded=False):
        st.dataframe(
            pd.DataFrame([
                {
                    "口径": "ERP 线上（主）",
                    "利润桥": "净销售 = gross − refund；贡献利润 = 净销售 − fee(合并) − 商品成本(USD)",
                    "对账": "预期 gross_cents vs 应收 due_amount；diff = 预期 − 实际",
                    "限制": "广告前口径；头程与管理费未知；跨期不可独立验证",
                },
                {
                    "口径": "规格课堂（演示）",
                    "利润桥": "净销售 = 标价 − 折扣 − 退款；再扣商品成本、平台费、履约费、广告费",
                    "对账": "订单号 + 交易类型 + 币种 + 周期；支持一单多次结算与费率版本",
                    "限制": "教学口径，不代表 ERP 账簿，不可与 ERP 合并汇总",
                },
            ]),
            hide_index=True, width="stretch",
        )

    with st.expander("扣费范围表（课堂基准 / 最近一次运行）", expanded=False):
        classroom = build_profit_bridge(
            price="1000", discount="50", refund="100",
            product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee="150",
        )
        st.markdown("##### 课堂基准（1000 − 50 − 100 → 贡献利润 300 / 35.29%）")
        st.dataframe(
            pd.DataFrame([
                {"项目": item.item, "状态": item.status, "金额": _fmt(item.amount, "—"),
                 "证据来源": item.evidence_source, "说明": item.note}
                for item in build_classroom_fee_scope(classroom)
            ]),
            hide_index=True, width="stretch",
        )
        st.caption("真实 ERP：fee_cents 为平台费+履约费合并值；广告费店铺级未分摊；头程与管理费未知。")
        pa: ProfitAnalysis | None = st.session_state.get("fin_profit")
        if pa is not None:
            st.markdown("##### 最近一次运行汇总")
            st.dataframe(pd.DataFrame(_fee_scope_rows(pa.fee_scope)), hide_index=True, width="stretch")
            st.caption(f"run_id={pa.run_id} · 口径版本={pa.caliber_version} · 观察时间(UTC)={pa.observed_at}")

    with st.expander("差异与证据边界", expanded=False):
        st.markdown(
            "- **分类**：`confirmed`（对平）/ `hypothesis`（原因未证实）；未匹配分「有预期无结算」与「有结算无预期」。\n"
            "- **排序**：按金额影响、证据完整度、解决期限与可行动性，不按模型置信度。\n"
            "- **收款**：金额对平 ≠ 已收款；字段缺失或 `mismatch` 一律「待核实」；`balance=0` 只表示应收记录显示已结清。\n"
            "- **自检**：`settlement_cents = gross_cents − fee_cents − refund_cents`，不符仅提示核对。\n"
            "- **边界**：只读分析，不是银行到账核对，不替代 ERP 原始账簿与支付平台凭证。"
        )


# ------------------------------------------------------------------ Tab 2：利润桥与亏损拆解
def _fee_scope_rows(scope: Any) -> list[dict[str, Any]]:
    return [
        {"项目": item.item, "状态": item.status, "金额": _fmt(item.amount, "—"),
         "证据来源": item.evidence_source, "说明": item.note}
        for item in scope
    ]


def _render_profit_result(services: dict[str, Any]) -> None:
    pa: ProfitAnalysis | None = st.session_state.get("fin_profit")
    if pa is None:
        st.caption("点击「运行利润桥」查看净销售、贡献利润、扣费范围与报表口径比对。")
        return
    meta = pa.inputs_meta
    sm = pa.summary
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("纳入订单", f"{sm.included_orders}/{sm.total_orders}")
    c2.metric("净销售", _fmt(sm.net_sales))
    c3.metric("贡献利润（广告前）", _fmt(sm.contribution_profit))
    c4.metric("贡献率", _fmt_pct(sm.contribution_rate_pct))
    st.caption(f"{meta.get('label')} · {pa.run_id} · 观察时间(UTC)={pa.observed_at}")

    if sm.status != "OK":
        st.warning("；".join(sm.notes) if sm.notes else "利润桥汇总不可用")
    elif sm.notes:
        st.caption("；".join(sm.notes))
    if pa.refresh_delta is not None:
        _render_refresh_delta(pa.refresh_delta)

    if sm.status in ("OK", "RATE_UNDEFINED"):
        st.markdown("#### 利润桥拆解（广告前口径）")
        _render_waterfall_chart(sm)
        bridge_rows = [
            {"项目": "标价（gross）", "金额": _fmt(sm.gross)},
            {"项目": "− 退款", "金额": _fmt(sm.refund)},
            {"项目": "= 净销售", "金额": _fmt(sm.net_sales)},
            {"项目": "− 平台费 + 履约费（合并）", "金额": _fmt(sm.fee)},
            {"项目": "− 商品成本（USD）", "金额": _fmt(sm.cogs_usd)},
            {"项目": "− 广告费", "金额": "未扣（未分摊）"},
            {"项目": "− 头程与管理费", "金额": "未知"},
            {"项目": "= 贡献利润（广告前）", "金额": _fmt(sm.contribution_profit)},
            {"项目": "贡献率", "金额": _fmt_pct(sm.contribution_rate_pct)},
        ]
        with st.expander("利润桥拆解明细 / 扣费范围表（已扣 / 未扣 / 未知）", expanded=False):
            st.dataframe(pd.DataFrame(bridge_rows), hide_index=True, width="stretch")
            st.dataframe(pd.DataFrame(_fee_scope_rows(pa.fee_scope)), hide_index=True, width="stretch")

    with st.expander("逐单明细与停止订单", expanded=False):
        order_rows: list[dict[str, Any]] = []
        excluded_rows: list[dict[str, Any]] = []
        for o in pa.orders:
            order_rows.append({
                "订单号": o.order_sn, "状态": order_status_label(o.status), "停止码": o.stop_code or "—",
                "订单状态": o.order_status or "—", "支付状态": o.payment_status or "—", "币种": o.currency,
                "标价": _fmt(o.gross), "退款": _fmt(o.refund), "净销售": _fmt(o.net_sales),
                "费用(合并)": _fmt(o.fee), "商品成本USD": _fmt(o.cogs_usd_display),
                "贡献利润": _fmt(o.contribution_display), "贡献率": _fmt_pct(o.contribution_rate_pct),
                "汇率": _fmt(o.fx_rate), "汇率日期": o.fx_date or "—", "汇率来源": o.fx_source or "—",
                "汇率证据": o.fx_evidence_status or "未取历史证据",
                "结算恒等式": "通过" if o.settlement_identity_ok else ("不符" if o.settlement_identity_ok is False else "—"),
                "说明": o.note or "—",
            })
            if not o.included:
                excluded_rows.append({
                    "订单号": o.order_sn, "状态": order_status_label(o.status), "停止码": o.stop_code or "—",
                    "缺失字段": _join(o.missing_fields, ", "), "订单状态": o.order_status or "—",
                    "支付状态": o.payment_status or "—", "说明": o.note or "—",
                })
        if order_rows:
            st.dataframe(pd.DataFrame(order_rows), hide_index=True, width="stretch")
        else:
            st.info("所选范围内没有订单。")
        if excluded_rows:
            st.markdown("##### 未纳入 / 停止订单")
            st.dataframe(pd.DataFrame(excluded_rows), hide_index=True, width="stretch")

    with st.expander("报表口径穿透（报表 vs 订单复算）", expanded=False):
        if pa.report is None:
            st.warning(f"未取到报表：{pa.report_error or '报表接口不可用（不做口径对比，不猜测报表数字）'}")
        else:
            rep = pa.report
            if rep.status == "MATCH":
                st.success(
                    f"口径比对：MATCH（报表贡献利润 {_fmt(rep.report_contribution)} / 订单复算 {_fmt(rep.computed_contribution)}，"
                    f"差额 {_fmt(rep.delta_contribution, '—')}）"
                )
            elif rep.status == "DIFF":
                st.warning(
                    f"口径比对：DIFF（存在未解释差异，贡献利润差 {_fmt(rep.delta_contribution, '—')}）；"
                    "不认定平台错误，需按说明核对取数时点 / 范围 / 舍入。"
                )
            else:
                st.info("口径比对：UNAVAILABLE（报表缺失或订单明细复算不可用，不做对比）。")
            st.dataframe(
                pd.DataFrame([
                    {"指标": "净结算", "报表值": _fmt(rep.report_net_settlement, "—"), "订单明细复算": _fmt(rep.computed_net_settlement, "—"), "差额(报表−复算)": _fmt(rep.delta_net_settlement, "—")},
                    {"指标": "平台费用", "报表值": _fmt(rep.report_fee, "—"), "订单明细复算": _fmt(rep.computed_fee, "—"), "差额(报表−复算)": _fmt(rep.delta_fee, "—")},
                    {"指标": "售出成本(USD)", "报表值": _fmt(rep.report_cogs_usd, "—"), "订单明细复算": _fmt(rep.computed_cogs_usd, "—"), "差额(报表−复算)": _fmt(rep.delta_cogs_usd, "—")},
                    {"指标": "贡献利润", "报表值": _fmt(rep.report_contribution, "—"), "订单明细复算": _fmt(rep.computed_contribution, "—"), "差额(报表−复算)": _fmt(rep.delta_contribution, "—")},
                ]),
                hide_index=True, width="stretch",
            )
            st.caption(f"复算口径：{rep.scope_label}；source_count={_fmt(rep.report_source_count, '—')}")
            for note in rep.notes:
                st.markdown(f"- {note}")
            if rep.metrics:
                st.dataframe(
                    pd.DataFrame([{"指标": m[0], "展示值": m[1], "备注": m[2]} for m in rep.metrics]),
                    hide_index=True, width="stretch",
                )

    with st.expander("解释与导出", expanded=False):
        st.text(pa.explanation)
        _render_llm_controls(
            services, kind="profit", deterministic=pa.explanation, facts_summary=profit_facts_summary(pa.summary),
        )
        _download_json_button(
            services, kind="profit", run_id=pa.run_id,
            label="下载结果 JSON", key="fin-download-profit",
        )
        st.json(pa.evidence, expanded=False)


def _render_classroom_profit_panel(services: dict[str, Any]) -> None:
    """课堂基准可输入复算，汇率三要素缺失即停；与 ERP 口径隔离。"""
    if st.button("一键填充课堂基准（1000−50−100；1400 CNY ÷ 7）", key="fin-cl-fill"):
        st.session_state.update({
            "fin-cl-price": 1000.0, "fin-cl-discount": 50.0, "fin-cl-refund": 100.0,
            "fin-cl-cogs-cny": 1400.0, "fin-cl-fx": 7.0,
            "fin-cl-fx-date": "2026-01-01", "fin-cl-fx-source": "ERP 历史汇率证据（课堂示例）",
            "fin-cl-platform-fee": 120.0, "fin-cl-fulfillment-fee": 80.0, "fin-cl-ad-fee": 150.0,
        })
        st.rerun()

    c1, c2, c3, c4 = st.columns(4)
    price = _state_number("标价销售（USD）", key="fin-cl-price", default=1000.0)
    discount = _state_number("折扣（USD）", key="fin-cl-discount", default=50.0)
    refund = _state_number("退款（USD）", key="fin-cl-refund", default=100.0)
    cogs_cny = _state_number("商品成本（CNY）", key="fin-cl-cogs-cny", default=1400.0)

    c5, c6, c7 = st.columns(3)
    fx_rate = _state_number("汇率（1 USD = rate CNY）", key="fin-cl-fx", default=7.0, min_value=0.0)
    fx_date = _state_text("汇率日期（必填）", key="fin-cl-fx-date", default="2026-01-01")
    fx_source = _state_text("汇率来源（必填）", key="fin-cl-fx-source", default="ERP 历史汇率证据（课堂示例）")

    c8, c9, c10 = st.columns(3)
    platform_fee = _state_number("平台费（USD）", key="fin-cl-platform-fee", default=120.0)
    fulfillment_fee = _state_number("履约费（USD）", key="fin-cl-fulfillment-fee", default=80.0)
    ad_fee = _state_number("广告费（USD）", key="fin-cl-ad-fee", default=150.0)

    if st.button("运行课堂利润桥（缺汇率即停）", key="fin-cl-run"):
        result = services["finance_agent"].analyze_classroom_profit(
            price=price, discount=discount, refund=refund, cogs_cny=cogs_cny,
            fx_rate=fx_rate, fx_date=fx_date, fx_source=fx_source,
            platform_fee=platform_fee, fulfillment_fee=fulfillment_fee, ad_fee=ad_fee,
        )
        st.session_state["fin_classroom_profit"] = result
        st.session_state.pop("fin_cl_llm_result", None)

    result: ClassroomProfitResult | None = st.session_state.get("fin_classroom_profit")
    if result is None:
        st.caption("清空汇率日期或来源可验证缺证据即停。")
        return
    if result.status == "STOPPED":
        st.error(f"已停止：{result.stop_reason}")
        for note in result.notes:
            st.caption(note)
        return
    b = result.bridge
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("CNY 成本折算 USD", _fmt(result.usd_cost))
    m2.metric("净销售", _fmt(b.net_sales))
    m3.metric("贡献利润", _fmt(b.contribution_profit))
    m4.metric("贡献率", _fmt_pct(b.contribution_rate_pct))
    st.caption(
        f"汇率元数据：{result.fx_direction} · rate={result.fx_rate} · 日期={result.fx_date} · 来源={result.fx_source}；"
        f"贡献利润={b.contribution_profit}；贡献率={_fmt_pct(b.contribution_rate_pct)}"
    )
    with st.expander("利润桥明细 / 扣费范围表 / 汇率口径说明", expanded=False):
        st.dataframe(
            pd.DataFrame([
                {"项目": "标价销售", "金额": _fmt(b.price)}, {"项目": "− 折扣", "金额": _fmt(b.discount)},
                {"项目": "− 退款", "金额": _fmt(b.refund)}, {"项目": "= 净销售", "金额": _fmt(b.net_sales)},
                {"项目": "− 商品成本（USD）", "金额": _fmt(b.product_cost)},
                {"项目": "− 平台费", "金额": _fmt(b.platform_fee)},
                {"项目": "− 履约费", "金额": _fmt(b.fulfillment_fee)},
                {"项目": "− 广告费", "金额": _fmt(b.ad_fee)},
                {"项目": "= 贡献利润", "金额": _fmt(b.contribution_profit)},
                {"项目": "贡献率", "金额": _fmt_pct(b.contribution_rate_pct)},
            ]),
            hide_index=True, width="stretch",
        )
        st.dataframe(pd.DataFrame(_fee_scope_rows(result.fee_scope)), hide_index=True, width="stretch")
        for note in result.notes:
            st.caption(note)
        st.caption("汇率 7 → 6.5 时 1400 CNY 成本由 200.00 USD 变为 215.38 USD；历史订单按该单保存汇率核算。")


# ------------------------------------------------------------------ Tab 3：结算对账与差异定位
def _priority_rows(priorities: dict[tuple[str, str], Any]) -> list[dict[str, Any]]:
    return [
        {
            "金额影响规模": p.impact_scale,
            "证据完整度": p.evidence_completeness,
            "解决期限": p.resolution_deadline,
            "可行动性": p.actionability,
        }
        for p in priorities.values()
    ]


def _settlement_row_dict(row: Any, kind_label: str = "", priority: Any = None) -> dict[str, Any]:
    full = {
        "类型": kind_label or row.classification,
        "原单号": row.order_sn, "交易类型": row.transaction_type, "币种": row.currency, "期间": row.period,
        "预期(gross)": _fmt(row.expected_amount, "—"), "实际(due)": _fmt(row.actual_amount, "—"),
        "差额(预期−实际)": _fmt(row.diff, "—"), "方向": row.diff_direction, "分类": row.category,
        "金额影响规模": priority.impact_scale if priority else "—",
        "证据完整度": priority.evidence_completeness if priority else "—",
        "解决期限": priority.resolution_deadline if priority else "—",
        "可行动性": priority.actionability if priority else "—",
        "证据状态": row.evidence_status or "缺失", "收款核验": row.verification,
        "原记录ID": _join(row.actual_record_ids, ", "), "凭证ID": _join(row.voucher_ids, ", "),
        "订单状态": row.order_status or "—", "支付状态": row.payment_status or "—",
        "待验证假设": row.hypothesis, "下一步取证": row.next_step, "说明": row.note or row.verification_note or "—",
    }
    compact_keys = (
        "类型", "原单号", "预期(gross)", "实际(due)", "差额(预期−实际)", "方向", "分类",
        "金额影响规模", "证据完整度", "解决期限", "收款核验", "下一步取证", "说明",
    )
    return {k: full[k] for k in compact_keys} if not st.session_state.get("fin-show-full-cols", False) else full


def _render_dispute_evidence(evidence: FeeDisputeEvidence, *, key_prefix: str) -> None:
    st.markdown("##### 费用争议证据清单")
    if evidence.status == "待核对":
        st.warning("缺适用费率版本：仅标记差异并生成待补清单，不认定平台收费错误。")
    elif evidence.status == "证据清单已生成":
        st.info(f"按费率版本 {evidence.fee_rate_version} 生成证据清单；仍为待验证假设，禁止自动发起争议。")
    else:
        st.caption(evidence.notes[0] if evidence.notes else "无费用差异。")
    if evidence.items:
        display_fields = ["交易 ID", "费用类型", "日期与金额", "适用地区", "商品规格", "费率版本", "计算差额", "附件", "责任人", "原记录 ID", "凭证 ID"]
        st.dataframe(
            pd.DataFrame([{k: item.get(k, "—") for k in display_fields} for item in evidence.items]),
            hide_index=True, width="stretch",
        )
    for note in evidence.notes:
        st.caption(note)


def _render_refund_cost_reversal_panel(services: dict[str, Any]) -> None:
    st.markdown("##### 退款成本回转与存货处置判定（不自动冲回已核定净成本）")
    c1, c2, c3 = st.columns(3)
    rtype = c1.selectbox("退款类型", options=[*REFUND_TYPES, "未知"], key="fin-rev-type")
    inspection = c2.text_input("检验记录", key="fin-rev-inspection", value="")
    disposition = c3.text_input("库存处置记录", key="fin-rev-disposition", value="")
    cost_evidence = st.text_input("成本冲回证据", key="fin-rev-cost-evidence", value="")
    if st.button("生成判定", key="fin-rev-run"):
        st.session_state["fin_cost_reversal"] = services["finance_agent"].assess_refund_cost_reversal(
            rtype, inspection_record=inspection, disposition_record=disposition,
            cost_reversal_evidence=cost_evidence,
        )
    rev: RefundCostReversal | None = st.session_state.get("fin_cost_reversal")
    if rev is not None:
        st.dataframe(
            pd.DataFrame([{
                "退款类型": rev.refund_type, "判定": rev.status,
                "成本回转依据": rev.cost_reversal_basis, "存货处置": rev.inventory_disposition,
                "所需证据": _join(rev.evidence_required, "；"), "说明": rev.note,
            }]),
            hide_index=True, width="stretch",
        )


def _render_classroom_recon_panel(services: dict[str, Any]) -> None:
    """课堂对账与一单多次结算（行膨胀）+ 费率版本争议清单；与 ERP 口径隔离。"""
    if st.button("一键填充课堂对账（一单两条结算 + 缺费率版本）", key="fin-cr-fill"):
        st.session_state.update({
            "fin-cr-sn": "SO-CLASS-001", "fin-cr-expected": 100.0,
            "fin-cr-actuals": "95, 3", "fin-cr-currency": "USD", "fin-cr-period": "2026-01",
            "fin-cr-ver": "", "fin-cr-region": "", "fin-cr-spec": "", "fin-cr-owner": "财务",
        })
        st.rerun()

    c1, c2, c3, c4 = st.columns(4)
    sn = _state_text("订单号", key="fin-cr-sn", default="SO-CLASS-001")
    expected = _state_number("预期应结算", key="fin-cr-expected", default=100.0)
    actuals_text = _state_text("实际结算明细（逗号分隔）", key="fin-cr-actuals", default="95, 3")
    currency = _state_text("币种", key="fin-cr-currency", default="USD")
    c5, c6, c7, c8 = st.columns(4)
    period = _state_text("周期", key="fin-cr-period", default="2026-01")
    fee_ver = _state_text("费率版本（留空=待核对）", key="fin-cr-ver")
    region = _state_text("适用地区", key="fin-cr-region")
    spec = _state_text("商品规格", key="fin-cr-spec")
    owner = _state_text("责任人", key="fin-cr-owner", default="财务")

    if st.button("运行课堂对账", key="fin-cr-run"):
        try:
            st.session_state["fin_classroom_recon"] = reconcile_classroom(
                order_sn=sn, expected=expected, actuals=_parse_decimal_list(actuals_text),
                currency=currency, period=period, fee_rate_version=fee_ver,
                region=region, product_spec=spec, owner=owner,
            )
        except Exception as exc:  # noqa: BLE001
            st.error(_scrub_error(exc, services["settings"]))

    cr: dict[str, Any] | None = st.session_state.get("fin_classroom_recon")
    if cr is None:
        st.caption("同一匹配键（订单号 + 交易类型 + 币种 + 周期）下可录入多条结算明细，规则不直接相减，先做行膨胀检查。")
        return
    res = cr["result"]
    priorities: dict[tuple[str, str], Any] = cr["priorities"]
    all_rows = [*res.differences, *res.row_inflated, *res.unmatched_expected, *res.unmatched_actual, *res.currency_mismatch, *res.pending_evidence]
    m1, m2, m3 = st.columns(3)
    m1.metric("金额对平", f"{res.amount_matched} 单")
    m2.metric("行膨胀/差异/未匹配", f"{len(res.row_inflated)} / {len(res.differences)} / {len(res.unmatched_expected) + len(res.unmatched_actual)}")
    m3.metric("费率版本", fee_ver or "缺失（待核对）")
    if all_rows:
        st.dataframe(
            pd.DataFrame([
                _settlement_row_dict(row, priority=priorities.get((row.order_sn, row.classification)))
                for row in all_rows
            ]),
            hide_index=True, width="stretch",
        )
    else:
        st.success("按匹配键逐条核对后金额对平、无行膨胀。")
    for note in res.notes:
        st.caption(note)
    with st.expander("费用争议证据清单", expanded=False):
        _render_dispute_evidence(cr["dispute"], key_prefix="classroom")


def _render_recon_result(services: dict[str, Any]) -> None:
    ra: ReconAnalysis | None = st.session_state.get("fin_recon")
    if ra is None:
        st.caption("点击「运行结算对账」查看金额差异、未匹配与收款核验状态。")
        return
    res = ra.result
    priorities = services["finance_agent"].difference_priorities(res)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("金额对平", f"{res.amount_matched} 单")
    c2.metric("金额差异", f"{len(res.differences)} 单")
    c3.metric("有预期无结算", f"{len(res.unmatched_expected)} 单")
    c4.metric("有结算无预期", f"{len(res.unmatched_actual)} 单")
    st.caption(f"{ra.inputs_meta.get('label')} · {ra.run_id} · 观察时间(UTC)={ra.observed_at}")
    if ra.refresh_delta is not None:
        _render_refresh_delta(ra.refresh_delta)

    st.checkbox("显示完整证据列（记录 ID / 凭证 / 假设）", key="fin-show-full-cols", value=False)
    st.markdown("#### 差异表")
    if res.differences:
        st.dataframe(
            pd.DataFrame([
                _settlement_row_dict(row, priority=priorities.get((row.order_sn, row.classification)))
                for row in res.differences
            ]),
            hide_index=True, width="stretch",
        )
        st.caption("差异 = 预期(gross) − 实际(due)；正 = 应收少记，负 = 应收多记；有差异一律待验证，不认定平台错误。")
    else:
        st.caption("无金额差异。")

    extra_rows: list[dict[str, Any]] = []
    for row in res.unmatched_expected:
        extra_rows.append(_settlement_row_dict(row, "有预期无结算", priorities.get((row.order_sn, row.classification))))
    for row in res.unmatched_actual:
        extra_rows.append(_settlement_row_dict(row, "有结算无预期", priorities.get((row.order_sn, row.classification))))
    for row in res.row_inflated:
        extra_rows.append(_settlement_row_dict(row, "一单多条（待逐条核对）", priorities.get((row.order_sn, row.classification))))
    for row in res.currency_mismatch:
        extra_rows.append(_settlement_row_dict(row, "币种不一致", priorities.get((row.order_sn, row.classification))))
    for row in res.pending_evidence:
        extra_rows.append(_settlement_row_dict(row, "待补证据（查询失败/金额缺失）", priorities.get((row.order_sn, row.classification))))
    if extra_rows:
        with st.expander(f"未匹配与待核对明细（{len(extra_rows)} 条，展开查看）", expanded=False):
            st.markdown("#### 未匹配与待核对")
            st.dataframe(pd.DataFrame(extra_rows), hide_index=True, width="stretch")
            st.caption("「有预期无结算」与「有结算无预期」方向相反，后者可能为调账/补扣、跨期、同步遗漏或其他业务收支，不强行匹配订单。")

    with st.expander(f"费用争议证据清单（基于本次 {len(res.differences)} 条差异）", expanded=False):
        c1, c2, c3 = st.columns(3)
        fee_ver = c1.text_input("适用费率版本（留空=待核对）", key="fin-dispute-ver", value="")
        region = c2.text_input("适用地区", key="fin-dispute-region", value="")
        spec_text = c3.text_input("商品规格", key="fin-dispute-spec", value="")
        owner = st.text_input("责任人", key="fin-dispute-owner", value="财务")
        if st.button("生成证据清单（不发起争议）", key="fin-dispute-run"):
            st.session_state["fin_dispute_evidence"] = services["finance_agent"].build_dispute_evidence(
                res.differences, fee_rate_version=fee_ver, region=region, product_spec=spec_text, owner=owner,
            )
        dispute: FeeDisputeEvidence | None = st.session_state.get("fin_dispute_evidence")
        if dispute is not None:
            if dispute.fee_rate_version != (fee_ver.strip() or None):
                st.caption("费率版本等输入已变化，请重新点击生成以刷新清单。")
            _render_dispute_evidence(dispute, key_prefix="erp")

    with st.expander("退款单核对 / 商业发票 / 待补明细 / 对平明细", expanded=False):
        if res.refund_checks:
            st.markdown("#### 退款单核对（从主对账分流；退款不自动冲回已核定成本）")
            st.dataframe(
                pd.DataFrame([
                    {
                        "订单号": r.order_sn, "币种": r.currency, "订单退款(refund_cents)": _fmt(r.refund_amount, "—"),
                        "标价": _fmt(r.gross, "—"), "订单状态": r.order_status or "—", "退款状态": r.refund_status or "—",
                        "退货单号": r.return_no or "—", "退货状态": r.return_state or "—",
                        "退货单退款金额": _fmt(r.return_refund_amount, "—"), "refund_view.actual": _fmt(r.refund_view_actual, "—"),
                        "refund_view证据": r.refund_view_evidence or "—",
                        "AR due": _fmt(r.ar_due_amount, "—"), "AR证据状态": r.ar_evidence_status or "缺失",
                        "AR记录ID": _join(r.ar_record_ids, ", "), "核对结果": refund_check_label(r.check_status), "说明": r.note,
                    }
                    for r in res.refund_checks
                ]),
                hide_index=True, width="stretch",
            )

        if res.invoice_checks:
            st.markdown("#### 商业发票逐单匹配（仅 confirmed 有效，draft/void 不计有效）")
            st.dataframe(
                pd.DataFrame([
                    {
                        "订单号": inv.order_sn, "订单ID": inv.order_id or "—", "订单币种": inv.order_currency,
                        "订单毛额(gross)": _fmt(inv.order_gross, "—"),
                        "发票数": inv.invoice_count, "confirmed": inv.confirmed_count,
                        "draft": inv.draft_count, "void": inv.void_count,
                        "发票号": _join(inv.invoice_nos, ", "), "有效发票号": inv.valid_invoice_no or "—",
                        "有效发票金额": _fmt(inv.valid_invoice_amount, "—"),
                        "有效发票币种": inv.valid_invoice_currency or "—",
                        "差额(毛额−发票)": _fmt(inv.diff, "—"),
                        "校验结果": invoice_check_label(inv.check_status), "说明": inv.note,
                    }
                    for inv in res.invoice_checks
                ]),
                hide_index=True, width="stretch",
            )
            st.caption("发票一致仅代表登记发票与订单毛额/币种一致，不代表已收款或银行到账。")

        if res.unpriced:
            st.markdown("#### 待补明细（缺 economics：不计算预期，不以顶层 amount 替代）")
            st.dataframe(
                pd.DataFrame([
                    {
                        "订单号": u.order_sn, "订单ID": u.order_id or "—", "币种": u.currency,
                        "订单状态": u.order_status or "—", "支付状态": u.payment_status or "—",
                        "原因": u.reason, "应收参照 due": _fmt(u.ar_due_amount, "—"),
                        "应收记录ID": _join(u.ar_record_ids, ", "), "说明": u.note,
                    }
                    for u in res.unpriced
                ]),
                hide_index=True, width="stretch",
            )

        st.markdown(f"#### 对平明细（{len(res.matched_rows)} 单：金额对平 ≠ 已收款）")
        if res.matched_rows:
            st.dataframe(
                pd.DataFrame([
                    {
                        "订单号": m.order_sn, "币种": m.currency, "期间": m.period,
                        "预期": _fmt(m.expected_amount), "实际": _fmt(m.actual_amount),
                        "AR记录ID": _join(m.actual_record_ids, ", "), "凭证ID": _join(m.voucher_ids, ", "),
                        "evidence_status": m.evidence_status or "缺失", "收款核验": m.verification,
                        "核验说明": m.verification_note, "订单状态": m.order_status or "—",
                    }
                    for m in res.matched_rows
                ]),
                hide_index=True, width="stretch",
            )
        else:
            st.caption("无对平记录。")

    with st.expander("口径限制 / 解释与导出 / 应付参考", expanded=False):
        if res.notes:
            for note in res.notes:
                st.markdown(f"- {note}")
        st.text(ra.explanation)
        _render_llm_controls(
            services, kind="recon", deterministic=ra.explanation, facts_summary=recon_facts_summary(res),
        )
        _download_json_button(
            services, kind="recon", run_id=ra.run_id, label="下载结果 JSON", key="fin-download-recon",
        )
        st.json(ra.evidence, expanded=False)
        st.markdown("##### 应付账款参考查询（不参与销售结算差异）")
        if st.session_state.get("fin-source") == SOURCE_ERP:
            ap_sn = st.text_input("应付单号 / 采购单号", key="fin-ap-order", value="")
            if st.button("查询应付（只读）", key="fin-ap-query"):
                try:
                    st.session_state["fin_ap_preview"] = query_payable_preview(services["adapter"], ap_sn)
                except Exception as exc:  # noqa: BLE001
                    st.error(_scrub_error(exc, services["settings"]))
            preview = st.session_state.get("fin_ap_preview")
            if preview:
                items = preview.get("items") or []
                if items:
                    st.dataframe(
                        pd.DataFrame([
                            {
                                "order_sn": i.get("order_sn"), "币种": i.get("currency"),
                                "ordered_amount": i.get("ordered_amount"), "due_amount": i.get("due_amount"),
                                "recorded_paid": i.get("recorded_paid"), "reversed_amount": i.get("reversed_amount"),
                                "balance": i.get("balance"), "evidence_status": i.get("evidence_status"),
                                "order_status": i.get("order_status"), "voucher_ids": _join(i.get("voucher_ids") or [], ", "),
                            }
                            for i in items
                        ]),
                        hide_index=True, width="stretch",
                    )
                else:
                    st.caption(f"未找到应付记录（order_sn={preview.get('order_sn')}，total={preview.get('total')}）。")
                for note in preview.get("notes") or []:
                    st.caption(note)
        else:
            st.caption("演示金样不含应付数据；切换真实 ERP 后可按单号查询。")


# ------------------------------------------------------------------ Tab 4：敏感性与多 SKU 决策
def _render_sensitivity_rows(rows: Any, delta: Any, *, source_label: str, note: str) -> None:
    if not rows:
        st.caption(note or "敏感性不可用（基准缺失）")
        return
    st.dataframe(
        pd.DataFrame([
            {
                "因素": row.label, "变动": f"+{delta}",
                "变动前贡献利润": _fmt(row.before_contribution), "变动后贡献利润": _fmt(row.after_contribution),
                "变化": _fmt(row.change), "变动前贡献率": _fmt_pct(row.rate_before_pct),
                "变动后贡献率": _fmt_pct(row.rate_after_pct),
                "责任动作": row.responsibility_action, "责任方": row.action_owner,
            }
            for row in rows
        ]),
        hide_index=True, width="stretch",
    )
    with st.expander("对比图", expanded=False):
        _render_sensitivity_chart(rows, delta)
    st.caption(f"{source_label}：{note or ''}")


def _render_sensitivity_tab(services: dict[str, Any]) -> None:
    agent: FinanceAgent = services["finance_agent"]
    delta = st.number_input("单因素变动量（每次只改一项）", key="fin-sens-delta", value=50.0, min_value=0.01, step=10.0)

    pa: ProfitAnalysis | None = st.session_state.get("fin_profit")
    if pa is not None:
        st.markdown("#### ERP 基准敏感性（广告前口径）")
        sens = agent.sensitivity_for_summary(pa.summary, delta=delta)
        _render_sensitivity_rows(
            sens.rows, sens.delta, source_label=f"基准 {pa.run_id}", note=sens.note or "",
        )
    else:
        st.caption("先在「利润桥」运行一次，即可对真实基准做敏感性对比。")

    cl: ClassroomProfitResult | None = st.session_state.get("fin_classroom_profit")
    with st.expander("课堂基准敏感性（与 ERP 口径隔离）", expanded=False):
        if cl is not None and cl.status != "OK":
            st.caption("课堂利润桥当前不可用（缺汇率或成本），不做课堂敏感性。")
        else:
            if cl is None:
                cl = agent.analyze_classroom_profit(
                    price="1000", discount="50", refund="100", cogs_cny="1400",
                    fx_rate="7", fx_date="2026-01-01", fx_source="课堂基准",
                    platform_fee="120", fulfillment_fee="80", ad_fee="150",
                )
            cs = agent.classroom_sensitivity(cl, delta=delta)
            _render_sensitivity_rows(cs["rows"], cs["delta"], source_label="课堂基准", note=str(cs.get("note") or ""))

    with st.expander("多 SKU 利润率合计（先汇总金额再算比率）", expanded=False):
        c1, c2, c3, c4 = st.columns([1.2, 1, 1, 1.2])
        sku_a_net = c1.number_input("SKU A 净销售", key="fin-msku-a-net", value=100.0)
        sku_a_profit = c2.number_input("SKU A 贡献利润", key="fin-msku-a-profit", value=10.0)
        sku_b_net = c3.number_input("SKU B 净销售", key="fin-msku-b-net", value=1000.0)
        sku_b_profit = c4.number_input("SKU B 贡献利润", key="fin-msku-b-profit", value=900.0)
        complete = st.checkbox("成本完整（取消勾选模拟缺成本）", key="fin-msku-complete", value=True)
        currency = st.selectbox("币种（不同币种不可合并）", options=["USD", "CNY"], key="fin-msku-currency")
        agg = agent.aggregate_multi_sku((
            SkuContribution("A", sku_a_net, sku_a_profit, currency=currency, complete=complete),
            SkuContribution("B", sku_b_net, sku_b_profit, currency=currency, complete=complete),
        ))
        if agg.status != "OK":
            st.warning(f"合计状态 {agg.status}：{agg.note}")
            st.dataframe(pd.DataFrame(agg.sku_rates or [{"说明": agg.note}]), hide_index=True, width="stretch")
        else:
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("合计净销售", _fmt(agg.total_net_sales))
            m2.metric("合计贡献利润", _fmt(agg.total_contribution))
            m3.metric("合计贡献率（正确）", _fmt_pct(agg.contribution_rate_pct))
            m4.metric("行均值（仅对照，禁止使用）", _fmt_pct(agg.row_mean_rate_pct))
            st.dataframe(pd.DataFrame([
                {"SKU": r["sku"], "净销售": _fmt(r["net_sales"]), "贡献利润": _fmt(r["contribution"]),
                 "单行贡献率": _fmt_pct(r["rate_pct"])}
                for r in agg.sku_rates
            ] + [
                {"SKU": "合计（先加金额再算比率）", "净销售": _fmt(agg.total_net_sales),
                 "贡献利润": _fmt(agg.total_contribution), "单行贡献率": _fmt_pct(agg.contribution_rate_pct)}
            ]), hide_index=True, width="stretch")
            st.caption("贡献率 = Σ贡献利润 ÷ Σ净销售；成本缺失或净销售 ≤ 0 时不输出正常利润率。")


# ------------------------------------------------------------------ Tab 5：历史与回刷
def _render_history_tab(services: dict[str, Any]) -> None:
    st.caption("每次运行独立留存（run_id + 口径版本 + 观察时间），永不覆盖旧结论。")
    agent: FinanceAgent = services["finance_agent"]
    runs = agent.history()
    if not runs:
        st.info("暂无运行记录：先在「利润桥」或「结算对账」运行一次。")
        return
    st.dataframe(
        pd.DataFrame([
            {
                "run_id": r.get("run_id"),
                "类型": "利润桥" if r.get("kind") == "profit" else "结算对账",
                "口径版本": r.get("caliber_version"),
                "数据源": "演示金样" if r.get("source") == "demo" else "真实 ERP",
                "SKU": r.get("sku") or "全部",
                "业务期间": f"{r.get('date_from')} ~ {r.get('date_to')}",
                "观察时间(UTC)": r.get("observed_at"),
                "摘要": r.get("summary_text") or "",
            }
            for r in runs
        ]),
        hide_index=True, width="stretch",
    )
    with st.expander("对比两次运行", expanded=False):
        if len(runs) >= 2:
            # 仅在同类型（利润桥 / 结算对账）之间对比：默认取最新一条同类型记录作对比基准
            newest_kind = runs[0].get("kind")
            same_kind = [r for r in runs if r.get("kind") == newest_kind]
            options = [str(r.get("run_id")) for r in same_kind]
            if len(options) < 2:
                st.caption("至少两次同类型运行后可对比（当前最新类型不足两条）。")
            else:
                c1, c2 = st.columns(2)
                with c1:
                    before = st.selectbox("对比基准（较早）", options=options, index=min(1, len(options) - 1), key="fin-cmp-before")
                with c2:
                    after = st.selectbox("对比对象（较新）", options=options, index=0, key="fin-cmp-after")
                if st.button("对比所选两次运行", key="fin-cmp-run"):
                    try:
                        st.session_state["fin_cmp_delta"] = agent.compare_runs(before, after)
                    except Exception as exc:  # noqa: BLE001
                        st.error(f"{type(exc).__name__}: {exc}")
                delta: RefreshDelta | None = st.session_state.get("fin_cmp_delta")
                if delta is not None:
                    st.dataframe(
                        pd.DataFrame([
                            {"指标": label, "之前": b, "之后": a, "变化": d or "—"}
                            for label, b, a, d in delta.metric_deltas
                        ]),
                        hide_index=True, width="stretch",
                    )
                    for note in delta.notes:
                        st.caption(note)
        else:
            st.caption("至少两次同类型运行后可对比。")

    with st.expander("模型边界", expanded=False):
        st.caption("模型仅在给定事实内改写解释，输出经无证据因果词护栏；差异为待验证假设，禁止未经批准发起争议或改动账务。")


# ------------------------------------------------------------------ 页面入口
def render_finance_page(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.header("财务对账 Agent")
    st.caption(FINANCE_GOAL)

    source = st.radio("数据源", options=[SOURCE_DEMO, SOURCE_ERP], key="fin-source", horizontal=True, label_visibility="collapsed")
    is_erp = source == SOURCE_ERP
    suffix = "erp" if is_erp else "demo"

    with st.expander("分析范围与 ERP 参数（展开调整）", expanded=False):
        c1, c2, c3 = st.columns(3)
        with c1:
            sku = st.text_input(
                "SKU（可留空 = 全部）",
                key=f"fin-sku-{suffix}",
                value=ERP_DEFAULT_SKU if is_erp else DEMO_SKU,
                disabled=not is_erp,
            )
        with c2:
            date_from = st.date_input(
                "开始日期", key=f"fin-from-{suffix}",
                value=ERP_DEFAULT_DATE_FROM if is_erp else DEMO_DATE_FROM,
            )
        with c3:
            date_to = st.date_input(
                "结束日期", key=f"fin-to-{suffix}",
                value=ERP_DEFAULT_DATE_TO if is_erp else DEMO_DATE_TO,
            )
        c4, c5 = st.columns([2, 1])
        with c4:
            extra_text = st.text_input(
                "额外核对应收单号（逗号分隔，可选）",
                key=f"fin-extra-{suffix}",
                value="",
                disabled=not is_erp,
                help="按 order_sn 查询 /accounts-receivable，用于定位「有结算无预期」。",
            )
        with c5:
            max_orders = st.number_input(
                "单次最多核对订单数",
                key=f"fin-max-{suffix}",
                min_value=10,
                max_value=ERP_MAX_ORDERS_LIMIT,
                value=ERP_MAX_ORDERS_DEFAULT if is_erp else 10,
                step=10,
                disabled=not is_erp,
            )
        if is_erp and not settings.erp_credentials_ready():
            st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")
        if is_erp:
            st.caption("economics 仅部分订单返回；应收逐单查询，单次最多 500 单。")
    st.caption(
        f"当前范围：{'真实 ERP' if is_erp else '演示金样'} · SKU {sku or '全部'} · "
        f"{date_from} ~ {date_to} · 最多 {int(max_orders)} 单"
    )
    if date_from > date_to:
        st.error("开始日期不能晚于结束日期，请调整后再运行。")

    tab_caliber, tab_profit, tab_recon, tab_sens, tab_history = st.tabs([
        "口径", "利润桥", "结算对账", "决策分析", "运行历史",
    ])
    date_ok = date_from <= date_to

    with tab_caliber:
        _render_caliber_tab()

    with tab_profit:
        if st.button("运行利润桥", key="fin-profit-run", disabled=not date_ok):
            with st.spinner("正在计算利润桥、扣费范围与报表口径..."):
                try:
                    inputs = _load_inputs(
                        services, source=source, sku=sku, date_from=date_from, date_to=date_to,
                        max_orders=int(max_orders), extra_text=extra_text,
                    )
                    st.session_state["fin_profit"] = services["finance_agent"].analyze_profit(inputs)
                    st.session_state.pop("fin_profit_llm_result", None)
                except Exception as exc:  # noqa: BLE001 - 界面展示可读错误
                    st.error(_scrub_error(exc, settings))
                    hint = _error_hint(exc)
                    if hint:
                        st.caption(hint)
        _render_profit_result(services)
        with st.expander("课堂利润桥复算（与 ERP 口径隔离）", expanded=False):
            _render_classroom_profit_panel(services)

    with tab_recon:
        if st.button("运行结算对账", key="fin-recon-run", disabled=not date_ok):
            with st.spinner("正在逐单查询应收记录并核对（只读）..."):
                try:
                    inputs = _load_inputs(
                        services, source=source, sku=sku, date_from=date_from, date_to=date_to,
                        max_orders=int(max_orders), extra_text=extra_text,
                    )
                    st.session_state["fin_recon"] = services["finance_agent"].reconcile(inputs)
                    st.session_state.pop("fin_recon_llm_result", None)
                except Exception as exc:  # noqa: BLE001
                    st.error(_scrub_error(exc, settings))
                    hint = _error_hint(exc)
                    if hint:
                        st.caption(hint)
        _render_recon_result(services)
        with st.expander("课堂对账演示（一单多条结算 / 缺费率版本）", expanded=False):
            _render_classroom_recon_panel(services)
        with st.expander("退款成本回转判定", expanded=False):
            _render_refund_cost_reversal_panel(services)

    with tab_sens:
        _render_sensitivity_tab(services)

    with tab_history:
        _render_history_tab(services)


__all__ = ["render_finance_page", "FINANCE_GOAL", "FINANCE_NOTE", "SOURCE_DEMO", "SOURCE_ERP"]
