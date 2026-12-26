"""财务对账 Agent 页面（Streamlit）：口径与扣费范围 / SKU 利润桥 / 结算对账 / 月末回刷与历史。

口径来源：`docs/04_finance_recon_design.md` 与 `docs/03_profit_recon_erp_mapping.md`（利润与对账 ERP 字段映射）。
- 确定性计算：`src/rules/finance_profit.py`、`src/rules/settlement_recon.py`；
- 编排：`src/agents/finance.py`（只读 + 本地运行记录；不写 ERP、不发起争议、不改账务、不改退款）；
- 数据源：演示金样（SKU-A · 2026-01）或真实 ERP 只读 GET。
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
from src.rules.profit import build_profit_bridge  # noqa: E402

SOURCE_DEMO = "演示金样（SKU-A · 2026-01：§4.2 利润桥 / §4.4 对账示例）"
SOURCE_ERP = "真实 ERP（只读 GET：订单 + 应收 + 汇率证据 + 退货单 + 报表口径）"

FINANCE_GOAL = "先核口径、再拆要素、最后解释差异；回答「销售增长利润为何下降」「平台应结算与实际结算为何对不上」，以及 SKU 贡献利润与应收记录核对。"
FINANCE_NOTE = (
    "已上线四个页签：口径与扣费范围（四类口径 + 扣费范围表：已扣 / 已扣（合并）/ 未扣 / 未知）、"
    "SKU 利润桥（economics 订单级利润桥、广告前口径、缺汇率/缺成本/缺经济快照即停不按 0、报表口径穿透、单因素敏感性）、"
    "结算对账（订单 gross vs 应收 due_amount，差异=/+/- 方向、未匹配两方向、一单多条、退款单分流、收款核验待核实，"
    "以及按订单 ID 逐单匹配商业发票（仅 confirmed 有效，draft/void 不计有效），非银行到账核对）、"
    "月末回刷与历史（口径版本 + 观察时间的运行记录永不覆盖、同参数重跑自动对比）。只读分析，不写 ERP、不发起争议、不改账务、不改退款。"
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
    st.markdown("#### 四类口径（FR-042：先核口径，再拆要素，最后解释差异）")
    st.dataframe(
        pd.DataFrame([
            {"口径": d.name, "定义": d.definition, "证据来源": d.evidence_source, "使用边界": d.boundary}
            for d in CALIBER_DEFINITIONS
        ]),
        hide_index=True, width="stretch",
    )
    st.caption("口径版本：" + CALIBER_VERSION + "；任何同名「利润」都必须附扣费范围表，未知项不按 0 处理。")

    st.markdown("##### 课堂基准扣费范围表（FR-043：1000 − 50 − 100 = 850 净销售 → 贡献利润 300 → 贡献率 35.29%）")
    classroom = build_profit_bridge(
        price="1000", discount="50", refund="100",
        product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee="150",
    )
    st.dataframe(
        pd.DataFrame([
            {"项目": item.item, "状态": item.status, "金额": _fmt(item.amount, "—"),
             "证据来源": item.evidence_source, "说明": item.note}
            for item in build_classroom_fee_scope(classroom)
        ]),
        hide_index=True, width="stretch",
    )
    st.caption(
        "真实 ERP 数据中 economics.fee_cents 是「平台费 + 履约费」合并值 → 利润桥只列一行「已扣（合并）」；"
        "广告费为店铺/活动级 → 单 SKU 标「未扣（未分摊）」；头程与管理费未纳入 → 标「未知」。"
    )

    pa: ProfitAnalysis | None = st.session_state.get("fin_profit")
    if pa is not None:
        st.markdown("##### 本次利润桥汇总扣费范围表（来自最近一次运行）")
        st.dataframe(
            pd.DataFrame([
                {"项目": item.item, "状态": item.status, "金额": _fmt(item.amount, "—"),
                 "证据来源": item.evidence_source, "说明": item.note}
                for item in pa.fee_scope
            ]),
            hide_index=True, width="stretch",
        )
        st.caption(f"run_id={pa.run_id} · 口径版本={pa.caliber_version} · 观察时间(UTC)={pa.observed_at}")
    else:
        st.info("尚未运行利润桥：运行后此处显示本次汇总的扣费范围表（已扣 / 已扣（合并）/ 未扣 / 未知）。")

    st.markdown("##### 差异与证据边界速查")
    st.markdown(
        "- **差异分类**：`confirmed`（对平） / `hypothesis`（有差异，原因未证实）；未匹配两方向：`有预期无结算` / `有结算无预期`。\n"
        "- **收款核验**：金额对平 ≠ 已收款；`recorded_paid / reversed_amount / balance` 缺失保留「待核实」，"
        "`evidence_status=mismatch` 保留待核实；`balance=0` 只表示应收记录显示已结清，不能证明到账。\n"
        "- **恒等式自检**：`settlement_cents = gross_cents − fee_cents − refund_cents`，不符仅作数据质量提示（不阻断利润桥，但需核对）。\n"
        "- **边界**：对账不是银行到账核对；本模块只读分析，不替代 ERP 原始账簿、支付平台凭证或正式财务结账流程。"
    )


# ------------------------------------------------------------------ Tab 2：SKU 利润桥
def _fee_scope_rows(scope: Any) -> list[dict[str, Any]]:
    return [
        {"项目": item.item, "状态": item.status, "金额": _fmt(item.amount, "—"),
         "证据来源": item.evidence_source, "说明": item.note}
        for item in scope
    ]


def _render_profit_result(services: dict[str, Any]) -> None:
    pa: ProfitAnalysis | None = st.session_state.get("fin_profit")
    if pa is None:
        st.caption(
            "点击上方按钮运行。演示金样预期：净销售 150.00、贡献利润 120.00（广告前）、贡献率 80.00%、报表口径 MATCH；"
            "真实 ERP 默认示例：TEE-RD-XL @ 2025-12-01~2025-12-07（订单 33 单，需凭据）。"
        )
        return
    meta = pa.inputs_meta
    st.caption(
        f"run_id={pa.run_id} · 口径版本={pa.caliber_version} · 观察时间(UTC)={pa.observed_at} · {meta.get('label')}"
    )
    sm = pa.summary
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("纳入订单", f"{sm.included_orders}/{sm.total_orders}")
    c2.metric("净销售", _fmt(sm.net_sales))
    c3.metric("贡献利润（广告前）", _fmt(sm.contribution_profit))
    c4.metric("贡献率", _fmt_pct(sm.contribution_rate_pct))

    if sm.status != "OK":
        st.warning("；".join(sm.notes) if sm.notes else "利润桥汇总不可用")
    else:
        st.caption("；".join(sm.notes))
    if pa.refresh_delta is not None:
        _render_refresh_delta(pa.refresh_delta)

    if sm.status in ("OK", "RATE_UNDEFINED"):
        st.markdown("#### 利润桥（汇总 · 线上口径 / 广告前）")
        bridge_rows = [
            {"项目": "标价（gross）", "金额": _fmt(sm.gross), "口径说明": "economics.gross_cents 合计（订单额 / GMV 口径；已扣折扣）"},
            {"项目": "− 退款", "金额": _fmt(sm.refund), "口径说明": "economics.refund_cents 合计（退款单按快照计入净销售扣减）"},
            {"项目": "= 净销售", "金额": _fmt(sm.net_sales), "口径说明": "gross − refund（真实数据无单独折扣行）"},
            {"项目": "− 平台费 + 履约费（合并）", "金额": _fmt(sm.fee), "口径说明": "economics.fee_cents（未拆分，不能分别归因）"},
            {"项目": "− 商品成本（USD）", "金额": _fmt(sm.cogs_usd), "口径说明": "cogs_cny_cents ÷ fx_cny_per_usd（逐单高精度累加后按分舍入）"},
            {"项目": "− 广告费", "金额": "未扣（未分摊）", "口径说明": "店铺/活动级，不摊入单 SKU；贡献利润为广告前口径"},
            {"项目": "− 头程与管理费", "金额": "未知", "口径说明": "ERP 经济快照未提供，不得当作 0"},
            {"项目": "= 贡献利润（广告前）", "金额": _fmt(sm.contribution_profit), "口径说明": "净销售 − fee − 商品成本"},
            {"项目": "贡献率", "金额": _fmt_pct(sm.contribution_rate_pct),
             "口径说明": f"Σ贡献利润 ÷ Σ净销售（禁止行均值；各行均值仅作对照：{_fmt_pct(sm.row_mean_rate_pct)}）"},
        ]
        st.dataframe(pd.DataFrame(bridge_rows), hide_index=True, width="stretch")

        st.markdown("##### 扣费范围表（汇总口径）")
        st.dataframe(pd.DataFrame(_fee_scope_rows(pa.fee_scope)), hide_index=True, width="stretch")
        st.caption("状态取值：已扣 / 已扣（合并）/ 未扣 / 未知；任何同名「利润」均附带此表。")

    st.markdown("#### 逐单明细（订单级 economics；缺失不按 0）")
    order_rows: list[dict[str, Any]] = []
    excluded_rows: list[dict[str, Any]] = []
    for o in pa.orders:
        row = {
            "订单号": o.order_sn, "状态": order_status_label(o.status), "停止码": o.stop_code or "—",
            "订单状态": o.order_status or "—", "支付状态": o.payment_status or "—", "币种": o.currency,
            "标价": _fmt(o.gross), "退款": _fmt(o.refund), "净销售": _fmt(o.net_sales),
            "费用(合并)": _fmt(o.fee), "商品成本USD": _fmt(o.cogs_usd_display),
            "贡献利润": _fmt(o.contribution_display), "贡献率": _fmt_pct(o.contribution_rate_pct),
            "汇率": _fmt(o.fx_rate), "汇率日期": o.fx_date or "—", "汇率来源": o.fx_source or "—",
            "汇率证据": o.fx_evidence_status or "未取历史证据",
            "结算恒等式": "通过" if o.settlement_identity_ok else ("不符" if o.settlement_identity_ok is False else "—"),
            "说明": o.note or "—",
        }
        order_rows.append(row)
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
        with st.expander(f"未纳入 / 停止订单明细（{len(excluded_rows)} 单）", expanded=False):
            st.dataframe(pd.DataFrame(excluded_rows), hide_index=True, width="stretch")

    # 报表口径穿透
    st.markdown("#### 报表口径穿透（FR-047：/sales-report?kind=profit vs 订单明细复算）")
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
        st.caption(f"复算口径：{rep.scope_label}；source_count={_fmt(rep.report_source_count, '—')}；缺明细备注：{rep.missing_note or '—'}")
        for note in rep.notes:
            st.markdown(f"- {note}")
        if rep.metrics:
            with st.expander("报表原始 metrics（展示型字符串，仅作对照）", expanded=False):
                st.dataframe(
                    pd.DataFrame([{"指标": m[0], "展示值": m[1], "备注": m[2]} for m in rep.metrics]),
                    hide_index=True, width="stretch",
                )

    # 敏感性
    st.markdown(f"#### 敏感性分析（FR-053：单因素 +{pa.sensitivity.delta}，责任动作不同）")
    if pa.sensitivity.status != "OK":
        st.caption(pa.sensitivity.note or "敏感性不可用")
    else:
        st.dataframe(
            pd.DataFrame([
                {
                    "因素": row.label, "变动": f"+{row.delta}",
                    "变动前贡献利润": _fmt(row.before_contribution), "变动后贡献利润": _fmt(row.after_contribution),
                    "变化": _fmt(row.change), "变动前贡献率": _fmt_pct(row.rate_before_pct),
                    "变动后贡献率": _fmt_pct(row.rate_after_pct),
                    "责任动作": row.responsibility_action, "责任方": row.action_owner,
                }
                for row in pa.sensitivity.rows
            ]),
            hide_index=True, width="stretch",
        )
        st.caption(pa.sensitivity.note or "")

    with st.expander("证据化解释（确定性拼装：数字可复算；原因不装成事实）", expanded=True):
        st.text(pa.explanation)
        _render_llm_controls(
            services, kind="profit", deterministic=pa.explanation, facts_summary=profit_facts_summary(pa.summary),
        )
        _download_json_button(
            services, kind="profit", run_id=pa.run_id,
            label="下载本次利润桥结果 JSON（含口径版本与逐单明细快照）", key="fin-download-profit",
        )
    with st.expander("数据来源、口径证据与接口限制", expanded=False):
        st.json(pa.evidence, expanded=False)


# ------------------------------------------------------------------ Tab 3：结算对账
def _settlement_row_dict(row: Any, kind_label: str = "") -> dict[str, Any]:
    return {
        "类型": kind_label or row.classification,
        "原单号": row.order_sn, "交易类型": row.transaction_type, "币种": row.currency, "期间": row.period,
        "预期(gross)": _fmt(row.expected_amount, "—"), "实际(due)": _fmt(row.actual_amount, "—"),
        "差额(预期−实际)": _fmt(row.diff, "—"), "方向": row.diff_direction, "分类": row.category,
        "证据状态": row.evidence_status or "缺失", "收款核验": row.verification,
        "原记录ID": _join(row.actual_record_ids, ", "), "凭证ID": _join(row.voucher_ids, ", "),
        "订单状态": row.order_status or "—", "支付状态": row.payment_status or "—",
        "待验证假设": row.hypothesis, "下一步取证": row.next_step, "说明": row.note or row.verification_note or "—",
    }


def _render_recon_result(services: dict[str, Any]) -> None:
    ra: ReconAnalysis | None = st.session_state.get("fin_recon")
    if ra is None:
        st.caption(
            "点击上方按钮运行。演示金样预期：金额对平 1 单、差异 1 单（SO-DEMO-0001 应收少记 +5.00）、"
            "有结算无预期 1 单（SO-DEMO-EXT-01 30.00）、退款单分流 1 单、缺经济快照 1 单。"
        )
        return
    meta = ra.inputs_meta
    st.caption(
        f"run_id={ra.run_id} · 口径版本={ra.caliber_version} · 观察时间(UTC)={ra.observed_at} · {meta.get('label')}"
    )
    res = ra.result
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("金额对平", f"{res.amount_matched} 单")
    c2.metric("金额差异", f"{len(res.differences)} 单")
    c3.metric("有预期无结算", f"{len(res.unmatched_expected)} 单")
    c4.metric("有结算无预期", f"{len(res.unmatched_actual)} 单")
    refund_counts = {"matched": 0, "difference": 0, "pending_evidence": 0}
    for item in res.refund_checks:
        refund_counts[item.check_status] = refund_counts.get(item.check_status, 0) + 1
    invoice_counts: dict[str, int] = {}
    for item in res.invoice_checks:
        invoice_counts[item.check_status] = invoice_counts.get(item.check_status, 0) + 1
    invoice_matched = invoice_counts.get("matched", 0)
    invoice_issues = len(res.invoice_checks) - invoice_matched
    exposure = "；".join(f"{cur} {amt}" for cur, amt in sorted(res.exposure_by_currency.items())) or "0"
    st.caption(
        f"已比对 {res.compared_orders} 单（销售预期 {res.sale_expectations}）；对平中 evidence_status=verified "
        f"{res.amount_matched_evidence_verified} 单；一单多条 {len(res.row_inflated)} · 币种不一致 {len(res.currency_mismatch)} · "
        f"待补证据 {len(res.pending_evidence)} · 退款单分流 {res.refund_orders}（一致 {refund_counts.get('matched', 0)} / "
        f"差异 {refund_counts.get('difference', 0)} / 待补 {refund_counts.get('pending_evidence', 0)}）· 缺经济快照 {res.unpriced_orders} · "
        f"发票逐单匹配 {len(res.invoice_checks)}（一致 {invoice_matched} / 待核对 {invoice_issues}）；"
        f"涉核金额（不等于损失）：{exposure}"
    )
    if ra.refresh_delta is not None:
        _render_refresh_delta(ra.refresh_delta)

    st.markdown("#### 差异表（FR-049：可回溯到原单号 / 原记录 ID / 凭证 ID；按金额影响降序）")
    if res.differences:
        st.dataframe(
            pd.DataFrame([_settlement_row_dict(row) for row in res.differences]),
            hide_index=True, width="stretch",
        )
        st.caption("差异 = 预期(gross) − 实际(due)：正 = 应收少记，负 = 应收多记；分类 hypothesis = 原因未证实，不认定平台收费错误。")
    else:
        st.caption("无金额差异。")

    extra_rows: list[dict[str, Any]] = []
    for row in res.unmatched_expected:
        extra_rows.append(_settlement_row_dict(row, "有预期无结算"))
    for row in res.unmatched_actual:
        extra_rows.append(_settlement_row_dict(row, "有结算无预期"))
    for row in res.row_inflated:
        extra_rows.append(_settlement_row_dict(row, "一单多条（待逐条核对）"))
    for row in res.currency_mismatch:
        extra_rows.append(_settlement_row_dict(row, "币种不一致"))
    for row in res.pending_evidence:
        extra_rows.append(_settlement_row_dict(row, "待补证据（查询失败/金额缺失）"))
    st.markdown("#### 未匹配与待核对（两类未匹配方向相反，分开标注）")
    if extra_rows:
        st.dataframe(pd.DataFrame(extra_rows), hide_index=True, width="stretch")
        st.caption(
            "「有预期无结算」= 订单有、应收侧找不到记录；「有结算无预期」= 应收侧有、订单侧找不到记录（可能为平台调账/补扣、跨期、同步遗漏或其他业务收支），"
            "不要强行匹配到某一订单。"
        )
    else:
        st.caption("无未匹配或待核对项。")

    if res.refund_checks:
        st.markdown("#### 退款单核对（从主对账分流；退款不自动冲回已核定成本，FR-052）")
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
        st.markdown("#### 商业发票逐单匹配（FR-048 辅助佐证；仅 confirmed 有效，draft/void 不计有效）")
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
        st.caption(
            "按 /commercial-invoices?source_resource=sales-orders&source_id=订单ID 逐单查询（只读）。"
            "发票一致只代表登记发票与订单毛额/币种一致，不代表已收款、平台已结算或银行到账；"
            "未查到发票不据此认定违规。"
        )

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

    with st.expander(f"对平明细（{len(res.matched_rows)} 单：金额对平 ≠ 已收款）", expanded=False):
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
        st.caption("金额对平只表示 gross 与应收 due_amount 一致；是否收款以 recorded_paid 与凭证为准，本模块不做银行到账核对。")

    if res.notes:
        st.markdown("##### 口径与限制")
        for note in res.notes:
            st.markdown(f"- {note}")

    with st.expander("证据化解释（确定性拼装：数字可复算；差异只作待验证假设）", expanded=True):
        st.text(ra.explanation)
        _render_llm_controls(
            services, kind="recon", deterministic=ra.explanation, facts_summary=recon_facts_summary(res),
        )
        _download_json_button(
            services, kind="recon", run_id=ra.run_id,
            label="下载本次结算对账结果 JSON（含差异表与证据状态）", key="fin-download-recon",
        )

    with st.expander("数据来源、证据与接口限制", expanded=False):
        st.json(ra.evidence, expanded=False)

    with st.expander("应付账款参考查询（AP · 不参与销售结算差异）", expanded=False):
        st.caption("已作废 / 待提交采购单的应付不得计入已确认应付（联合 /purchase-orders.custom_order_sn 核对）；AP 仅作采购成本侧参考。")
        if st.session_state.get("fin-source") == SOURCE_ERP:
            ap_sn = st.text_input("应付单号 / 采购单号", key="fin-ap-order", value="")
            if st.button("查询应付（只读 /accounts-payable）", key="fin-ap-query"):
                try:
                    st.session_state["fin_ap_preview"] = query_payable_preview(services["adapter"], ap_sn)
                except Exception as exc:  # noqa: BLE001
                    settings = services["settings"]
                    st.error(_scrub_error(exc, settings))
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


# ------------------------------------------------------------------ Tab 4：历史与回刷
def _render_history_tab(services: dict[str, Any]) -> None:
    st.markdown("#### 月末回刷与口径版本（FR-054）")
    st.caption(
        "每次运行生成独立记录（run_id + 口径版本 + 业务日期 + 观察时间），永不覆盖旧结论；"
        "同参数重跑自动与上一版对比，历史结论可按 run_id 追溯口径版本与观察时间。"
    )
    agent: FinanceAgent = services["finance_agent"]
    runs = agent.history()
    if not runs:
        st.info("暂无运行记录：先在「SKU 利润桥」或「结算对账」页签运行一次。")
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
                "记录时间(UTC)": str(r.get("recorded_at") or "")[:19],
                "摘要": r.get("summary_text") or "",
            }
            for r in runs
        ]),
        hide_index=True, width="stretch",
    )
    if len(runs) >= 2:
        options = [str(r.get("run_id")) for r in runs]
        c1, c2 = st.columns(2)
        with c1:
            before = st.selectbox("对比基准（较早）", options=options, index=min(1, len(options) - 1), key="fin-cmp-before")
        with c2:
            after = st.selectbox("对比对象（较新）", options=options, index=0, key="fin-cmp-after")
        if st.button("对比所选两次运行（不修改历史）", key="fin-cmp-run"):
            try:
                st.session_state["fin_cmp_delta"] = agent.compare_runs(before, after)
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")
        delta: RefreshDelta | None = st.session_state.get("fin_cmp_delta")
        if delta is not None:
            st.markdown(f"##### 回刷对比：{delta.previous_run_id} → 所选运行（{delta.current_caliber_version}）")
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
        st.caption("至少有两次运行记录后可在此选择两次运行进行对比（类型须一致：利润桥 vs 利润桥 / 结算对账 vs 结算对账）。")


# ------------------------------------------------------------------ 页面入口
def render_finance_page(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.header("财务对账 Agent")
    st.write(FINANCE_GOAL)
    st.info(FINANCE_NOTE)

    source = st.radio("数据源", options=[SOURCE_DEMO, SOURCE_ERP], key="fin-source", horizontal=True)
    is_erp = source == SOURCE_ERP
    suffix = "erp" if is_erp else "demo"

    c1, c2, c3 = st.columns(3)
    with c1:
        sku = st.text_input(
            "SKU（真实 ERP 可留空 = 全部 SKU；演示金样固定 SKU-A）",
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
            "额外核对应收单号（逗号分隔，可选；用于「有结算无预期」）",
            key=f"fin-extra-{suffix}",
            value="",
            disabled=not is_erp,
            help="真实 ERP 按 order_sn 查询 /accounts-receivable；演示金样已内置 SO-DEMO-EXT-01。",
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
            help="真实 ERP 每单 1 次应收查询 + 有 economics 的订单 1 次历史汇率查询；超出即截断并记录。",
        )
    if is_erp and not settings.erp_credentials_ready():
        st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")
    if date_from > date_to:
        st.error("开始日期不能晚于结束日期，请调整后再运行。")
    if is_erp:
        st.caption(
            "真实 ERP 说明：economics 仅部分订单返回（2026 演示订单缺失，历史订单有）；"
            "accounts-receivable / accounts-payable 实测 limit 上限 100；应收逐单查询，单次最多 500 单。"
        )

    tab_caliber, tab_profit, tab_recon, tab_history = st.tabs(
        ["口径与扣费范围", "SKU 利润桥", "结算对账", "月末回刷与历史"]
    )
    date_ok = date_from <= date_to

    with tab_caliber:
        _render_caliber_tab()

    with tab_profit:
        if st.button(
            f"运行利润桥分析（口径版本 {CALIBER_VERSION}）",
            key="fin-profit-run",
            disabled=not date_ok,
        ):
            with st.spinner("正在按订单 economics 计算利润桥、扣费范围、报表口径与敏感性..."):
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

    with tab_recon:
        if st.button(
            "运行结算对账（订单 gross vs 应收 due_amount）",
            key="fin-recon-run",
            disabled=not date_ok,
        ):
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

    with tab_history:
        _render_history_tab(services)


__all__ = ["render_finance_page", "FINANCE_GOAL", "FINANCE_NOTE", "SOURCE_DEMO", "SOURCE_ERP"]
