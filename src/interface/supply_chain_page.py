"""智能供应链 Agent 页面（按规格 §7.2 四场景重建）。

场景页签：
1. 补货数量决策（FR-019~023）：确定性计算、停止条件、在途抵扣、活动剔除、审批路由；
2. 采购计划（供应商选择）（FR-024~026）：合规过滤、四维加权评分、推荐理由、采购计划；
3. 采购执行（下单与审批）（FR-027~033、FR-038）：PO 草稿、控制面策略判定、审批状态机、写回打桩、到货跟踪；
4. 端到端闭环与断点恢复（FR-034~037）：一键跑通、检查点、resume 续跑、到货确认。
辅助页签：销量预测 · 库存优化、审计看板 · 策略版本（FR-039~040）。

口径基准：docs/00_跨境电商 Agent 平台需求规格说明书.md V1.2；
数据源：真实 ERP 只读 GET / 本地 ERP 快照（离线，由 scripts/pull_erp_snapshot.py 从 ERP 拉取）；
PO 写回：写侧默认关闭时为本地打桩（erp_written=False），开启时真实写入 ERP 采购单。
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from src.adapters.erp_contracts import get_contract  # noqa: E402
from src.adapters.erp_snapshot import (  # noqa: E402
    LocalErpSnapshot,
    find_snapshot,
    list_snapshots,
)
from src.agents.inventory_optimization import (  # noqa: E402
    build_erp_inventory_inputs,
    run_inventory_optimization,
)
from src.agents.replenishment_codec import encode_run  # noqa: E402
from src.agents.replenishment_inputs import (  # noqa: E402
    build_erp_inputs,
)
from src.control.policy import PolicyVersion  # noqa: E402
from src.domain.errors import ERPAuthError, ERPTransportError  # noqa: E402
from src.interface.write_side import (  # noqa: E402
    WRITE_SIDE_SESSION_KEY,
    resolve_purchase_writer,
    write_receipt_caption,
    write_side_state,
)
from src.logging_utils import scrub  # noqa: E402
from src.rules.forecast import explain_forecast, forecast_sales  # noqa: E402
from src.rules.suppliers import select_supplier  # noqa: E402

_DECISION_METRIC_LABELS = (
    ("daily_avg", "日均销量（件/天）", "默认=最长窗口净销量 ÷ 窗口天数（剔除取消）；开启预测基线时=销量预测基线"),
    ("daily_avg_source", "日均销量来源", "longest_window = 规格最长窗口；forecast_baseline = 销量预测基线（显式开启）"),
    ("target_arrival_date", "目标到仓日", "观察日(as_of) + 交期(lead_time_days)"),
    ("target_qty", "目标库存", "日销 ×（交期 + 安全天数）"),
    ("effective_in_transit", "有效在途", "已确认、按货件号去重、ETA ≤ 目标到仓日"),
    ("net_gap", "净缺口", "max(0, 目标 − 现存 − FBA − 有效在途)"),
    ("suggested_qty", "建议补货量", "净缺口为 0 → 0；否则 ceil(max(净缺口, MOQ) ÷ 箱规) × 箱规"),
    ("cargo_value", "货值（CNY）", "建议补货量 × 成本"),
    ("status", "状态", "ok = 计算正常；stop = 触发停止条件"),
    ("approval_route", "审批路由", "按货值分级：auto / approval / multi_approval"),
    ("policy_decision", "控制面策略判定", "采购单不可撤销，必然审批；付款始终 deny"),
    ("policy_version", "策略版本", "账本盖章的策略版本，支持跨版本复算"),
)
_INVENTORY_FACT_LABELS = (
    ("on_hand", "现存", "本地仓库可售（available，缺省回退 quantity）"),
    ("fba", "FBA 可售", "FBA 仓可售（available，缺省回退 quantity）"),
    ("reserved", "预留", "账面 quantity − 可售 available（本地 + FBA 求和）"),
    ("unavailable", "不可用", "defective + unavailable_other；不参与净缺口扣减"),
)


_STOP_CODE_LABELS = {
    "missing_sales": "销量缺失",
    "invalid_rule": "补货规则非法",
    "invalid_carton": "箱规为 0 或非法",
    "missing_inventory": "库存快照缺失",
    "negative_inventory": "库存为负",
    "idempotency_conflict": "同幂等键换数量",
    "budget_conflict": "货值超预算（不擅自减量）",
    "no_compliant_supplier": "无合规供应商",
    "policy_deny": "策略判定 deny（辅助档只读）",
    "write_rejected": "写回权威校验拒绝",
    "write_error": "写回异常短路",
    "pipeline_error": "编排异常短路",
}


def _stop_hint(code: str | None) -> str:
    return _STOP_CODE_LABELS.get(code or "", "遇阻即停，不硬凑、不越权、不擅自减量") if code else ""


_BEIJING_TZ = timezone(timedelta(hours=8))


def _to_beijing_time(value: Any) -> str:
    """把状态时间（UTC ISO 字符串 / datetime）转为北京时间展示（YYYY-MM-DD HH:MM:SS）。"""
    if value is None or str(value).strip() == "":
        return ""
    dt: datetime | None = None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.fromisoformat(text) if fmt is None else datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return str(value)[:19].replace("T", " ")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # 本地状态时间均按 UTC 落盘
    return dt.astimezone(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _write_back_label(order: Any) -> str:
    """写回方式标签：真实写入 ERP 显示 ERP 单据号，本地打桩显式标注。"""
    receipt = (getattr(order, "write_receipt", None) or {}) if order is not None else {}
    return write_receipt_caption(receipt)


def _render_stop_banner(run: Any) -> None:
    if run is None:
        return
    if run.stopped:
        st.error(f"已停止（{run.stop_code} · {_stop_hint(run.stop_code)}）：{run.stop_message}")
        if getattr(run, "stop_code", None) == "idempotency_conflict":
            st.caption(
                "处理方式：同一幂等键此前已生成数量不同的草稿（系统不覆盖既有草稿、不重复下单）。"
                "请在「幂等键」填入新键（如 PO-TEE-RD-S-2026-03-31-V2）后重新运行；"
                "旧运行可在「3. 采购执行 / 4. 闭环恢复」查看。"
            )
    elif run.status == "FAILED":
        st.error(f"已失败（{run.stop_code} · {_stop_hint(run.stop_code)}）：{run.stop_message}（FR-034 失败短路，未继续后续环节）")


def _render_decision_details(services: dict[str, Any]) -> None:
    """场景 1：补货数量决策结果（FR-019~023）。"""
    run = st.session_state.get("repl_run")
    if run is None:
        return
    m = run.decision_metrics
    facts = run.inventory_facts

    st.divider()
    st.subheader("补货数量决策结果")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("状态", run.status, run.stop_code or "")
    c2.metric("建议补货量", "未知" if m.get("suggested_qty") is None else f"{m['suggested_qty']} 件")
    c3.metric("货值", "未知" if m.get("cargo_value") is None else f"¥{m['cargo_value']}")
    c4.metric("审批路由", "未知" if not m.get("approval_route") else str(m["approval_route"]))

    core_keys = (
        "daily_avg", "target_arrival_date", "target_qty", "effective_in_transit",
        "net_gap", "suggested_qty", "cargo_value", "approval_route",
    )
    label_by_key = {k: label for k, label, _ in _DECISION_METRIC_LABELS}
    st.markdown("#### 决策计算链（FR-019 确定性公式）")
    st.dataframe(
        pd.DataFrame([{
            "参数": label_by_key[k], "字段名": k,
            "值": "未知" if m.get(k) is None else str(m.get(k)),
        } for k in core_keys]),
        hide_index=True, width="stretch",
    )
    ev = run.evidence or {}
    if ev.get("activity_windows") or ev.get("activity_excluded_orders") or ev.get("activity_calendar") or ev.get("activity_calendar_note"):
        st.caption(
            f"活动峰值剔除：{ev.get('activity_calendar_note') or ev.get('activity_calendar') or '已加载活动日历'}；"
            f"剔除 {ev.get('activity_excluded_orders', 0)} 单 / {ev.get('activity_excluded_units', 0)} 件"
        )
    st.dataframe(
        pd.DataFrame([{"步骤": s.name, "状态": s.status, "说明": s.detail} for s in run.steps]),
        hide_index=True, width="stretch",
    )
    st.caption(f"检查点 {run.checkpoint_state} · run_id={run.run_id}")

    with st.expander("自然语言解释（FR-041）", expanded=True):
        st.write(run.explanation)

    with st.expander("完整计算链 / 预测 / 账本 / 证据与导出", expanded=False):
        rows = [
            {"分组": "决策计算链", "参数": label, "字段名": key, "含义": desc,
             "值": "未知" if m.get(key) is None else str(m.get(key))}
            for key, label, desc in _DECISION_METRIC_LABELS
        ] + [
            {"分组": "库存事实", "参数": label, "字段名": key, "含义": desc,
             "值": "未知" if facts.get(key) is None else str(facts.get(key))}
            for key, label, desc in _INVENTORY_FACT_LABELS
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        st.caption(
            "日均销量 = 自然销售窗口（剔除取消与活动峰值）最长窗口净销量 ÷ 天数；"
            "净缺口只扣可售 on_hand + fba + 有效在途；reserved 与 unavailable 仅作账面参照，不扣减。"
        )
        _render_forecast_summary(run.forecast)
        if run.ledger_records:
            lrows = [
                {
                    "记录": r["record_id"], "动作": r["action_type"], "对象": r["target"],
                    "风险": r["risk_level"], "结果": r["result"], "审批引用": r["approval_ref"],
                    "幂等键": r["idempotency_key"], "策略版本": r["policy_version"], "时间": r["created_at"],
                }
                for r in run.ledger_records
            ]
            st.dataframe(pd.DataFrame(lrows), hide_index=True, width="stretch")
        else:
            st.caption("本次运行无账本记录。")
        st.json(run.evidence, expanded=False)
        st.download_button(
            "下载本次运行 JSON",
            data=json.dumps(encode_run(run), ensure_ascii=False, indent=2, default=str).encode("utf-8"),
            file_name=f"补货运行_{run.run_id}.json",
            mime="application/json",
            key="repl-download-run",
        )


def _render_supplier_score_table(selection: Any) -> None:
    if not selection or not selection.ranked:
        return
    srows = [
        {
            "排名": s.rank,
            "供应商": s.supplier_code,
            "名称": s.supplier_name,
            "报价": str(s.price),
            "交期(天)": s.lead_days,
            "MOQ": s.moq,
            "价格分": str(s.price_score),
            "交期分": str(s.lead_score),
            "质量分": str(s.quality_score),
            "MOQ分": str(s.moq_score),
            "综合分": str(s.composite_score),
            "推荐": "推荐" if s.rank == 1 else "",
        }
        for s in selection.ranked
    ]
    st.dataframe(pd.DataFrame(srows), hide_index=True, width="stretch")
    if selection.excluded_non_compliant:
        st.caption(f"合规硬过滤剔除（compliance ≠ ok，不进评分）：{', '.join(selection.excluded_non_compliant)}")
    for reason in selection.reasons:
        st.markdown(f"- {reason}")


def _render_execution_details(services: dict[str, Any]) -> None:
    """场景 3：采购执行、审批与到货跟踪（FR-027~033、FR-037、FR-038）。"""
    run = st.session_state.get("repl_run")
    if run is None:
        return
    agent = services["agent"]
    order = getattr(run, "purchase_order", None)
    m = run.decision_metrics

    st.divider()
    st.subheader("采购执行状态")
    e1, e2, e3, e4 = st.columns(4)
    e1.metric("运行态", run.status, run.stop_code or "")
    e2.metric("采购单 PO 号", (order.po_no if order is not None and order.po_no else None) or "未生成（待审批）")
    e3.metric("货值", "未知" if m.get("cargo_value") is None else f"¥{m['cargo_value']}")
    e4.metric("审批状态", run.approval.state.value if run.approval else "—")

    if run.draft_receipt or run.approval or run.tracking or order:
        st.dataframe(pd.DataFrame([{
            "草稿回执": run.draft_receipt.receipt_id if run.draft_receipt else "—",
            "PO": (order.po_no if order and order.po_no else "待审批"),
            "采购单状态": order.status if order else "—",
            "审批单": run.approval.request_id if run.approval else "—",
            "审批状态": run.approval.state.value if run.approval else "—",
            "写回": _write_back_label(order),
        }]), hide_index=True, width="stretch")
        with st.expander("采购单 / 审批 / 到货明细", expanded=False):
            info = {
                "草稿回执": run.draft_receipt.receipt_id if run.draft_receipt else None,
                "草稿内容": dict(run.draft_receipt.payload) if run.draft_receipt else None,
                "采购单": {
                    "po_no": order.po_no, "sku": order.sku, "supplier_code": order.supplier_code,
                    "quantity": order.quantity, "unit_price": str(order.unit_price),
                    "cargo_value": str(order.cargo_value), "status": order.status,
                    "approval_ref": order.approval_ref,
                    "write_mode": order.write_mode, "write_receipt": order.write_receipt,
                } if order else None,
                "审批单": run.approval.request_id if run.approval else None,
                "审批状态": run.approval.state.value if run.approval else None,
                "审批链": list(run.approval.required_approvers) if run.approval else None,
                "已批准": list(run.approval.approved_by) if run.approval else None,
                "执行引用": run.approval.execution_ref if run.approval else None,
                "写回权威校验": (run.evidence or {}).get("write_authority_check"),
                "到货跟踪": run.tracking,
                "写回状态": _write_back_label(order),
            }
            st.json(info, expanded=False)

    # 审批与检查点恢复（FR-032 / FR-035）
    if run.status in ("PENDING_APPROVAL", "APPROVED"):
        st.markdown("#### 人工审批")
        approval_role = st.selectbox(
            "审批角色", options=["approver", "planner", "buyer", "viewer"], key="repl-approval-role",
        )
        st.caption("RBAC：仅 approver 可批准/驳回")
        col_a, col_b = st.columns(2)
        with col_a:
            approver = st.text_input("审批人", key="repl-approver", value="采购经理")
            if st.button("批准", key="repl-approve"):
                try:
                    st.session_state["repl_run"] = agent.approve(
                        run.run_id, approver=approver, role=approval_role
                    )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001 - 界面展示可读错误
                    st.error(f"{type(exc).__name__}: {exc}")
        with col_b:
            reason = st.text_input("驳回原因", key="repl-reject-reason", value="")
            if st.button("驳回", key="repl-reject"):
                try:
                    st.session_state["repl_run"] = agent.reject(
                        run.run_id, actor=approver, reason=reason, role=approval_role
                    )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")
        if run.status == "APPROVED":
            if st.button("resume（写 PO + 到货跟踪）", key="repl-resume"):
                try:
                    st.session_state["repl_run"] = agent.resume(
                        run.run_id, role="planner",
                        purchase_writer=resolve_purchase_writer(
                            services["settings"], services["client"],
                            session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY),
                        ),
                    )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")

    if order is not None and order.po_no:
        st.markdown("#### 到货跟踪（FR-037）")
        tc1, tc2 = st.columns([2, 1])
        with tc1:
            check_day = st.date_input("检查日期（>= ETA 视为已到）", key="repl-check-date", value=date.today())
        with tc2:
            st.markdown("&nbsp;")
            if st.button("刷新到货状态", key="repl-refresh-tracking"):
                try:
                    st.session_state["repl_run"] = agent.refresh_tracking(
                        run.run_id, check_date=check_day, erp=services["adapter"], role="viewer"
                    )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")


_SNAPSHOT_SOURCE_PREFIX = "本地 ERP 快照"
_SNAPSHOT_SOURCE = "本地 ERP 快照（离线）"
_SUPPLY_SOURCE_OPTIONS = [
    "真实 ERP（只读 GET）",
    _SNAPSHOT_SOURCE,
]
_DEFAULT_SKU = "TEE-RD-S"
_DEFAULT_AS_OF = date(2026, 3, 31)
_DEFAULT_BUDGET = 10000.0


def _pick_snapshot(key: str) -> dict[str, Any] | None:
    """选择本地 ERP 快照（data/erp_snapshots）。无可用快照时给出拉取命令提示。"""
    snaps = list_snapshots()
    if not snaps:
        st.warning(
            "暂无本地 ERP 快照：先运行 python scripts/pull_erp_snapshot.py --sku <SKU> --as-of <YYYY-MM-DD>"
        )
        return None
    # 默认优先纯 ERP 样本（无人工补充），其次按 SKU/日期排序
    snaps = sorted(
        snaps,
        key=lambda s: (
            bool((s.get("meta") or {}).get("supplemented")),
            not (s["sku"] == _DEFAULT_SKU and s["as_of"] == _DEFAULT_AS_OF.isoformat()),
            s["sku"],
            s["as_of"],
        ),
    )
    labels = {
        f"{s['sku']} @ {s['as_of']} · {'含本地补充' if (s.get('meta') or {}).get('supplemented') else '纯 ERP'} · "
        f"拉取 {str(s['meta'].get('pulled_at') or '')[:10]}": s
        for s in snaps
    }
    chosen = st.selectbox(
        "本地 ERP 快照", options=list(labels), key=key,
        help="来自 data/erp_snapshots；纯 ERP = 只读拉取，含本地补充 = 拉取后补齐缺失字段（演示用，明细见 meta.supplements）",
    )
    return labels[chosen]


def _render_snapshot_caption(info: dict[str, Any]) -> None:
    meta = info.get("meta") or {}
    ds = meta.get("datasets") or {}
    supplements = meta.get("supplements") or []
    if meta.get("supplemented"):
        origin = f"含 {len(supplements)} 项本地演示补充（非 ERP 实测，见快照 meta.supplements）"
    else:
        origin = "纯 ERP 只读拉取，无人工补充"
    st.caption(
        f"离线快照（{origin}）：{info['sku']} @ {info['as_of']}（ERP 只读拉取 {meta.get('pulled_at', '')}）；"
        f"销量订单 {ds.get('sales_orders')} / 库存 {ds.get('inventory')} / 报价 {ds.get('supplier_quotes')} / "
        f"供应商 {ds.get('suppliers')} / 促销 {ds.get('sales_policies')} 条；不访问网络、不写 ERP。"
    )
    if supplements:
        with st.expander(f"查看本地补充项（{len(supplements)} 项，非 ERP 实测）", expanded=False):
            for item in supplements:
                target = item.get("row") if item.get("op") == "add" else {
                    "match": item.get("match"), "set": item.get("set"),
                }
                st.markdown(f"- `{item.get('op')} {item.get('dataset')}`：{item.get('reason') or '—'}（{item.get('basis') or '本地演示补充'}）")
                st.json(target, expanded=False)


def _tag_snapshot_inputs(inputs: Any, snap: LocalErpSnapshot, info: dict[str, Any]) -> Any:
    evidence = dict(getattr(inputs, "evidence", {}) or {})
    evidence.update({
        "source": _SNAPSHOT_SOURCE,
        "snapshot_path": str(info.get("path")),
        "snapshot_pulled_at": snap.meta.get("pulled_at"),
        "snapshot_meta": {
            "sku": snap.sku,
            "as_of": snap.as_of.isoformat(),
            "datasets": snap.meta.get("datasets"),
            "sales_orders_scanned": snap.meta.get("sales_orders_scanned"),
            "supplemented": bool(snap.meta.get("supplemented")),
        },
        "snapshot_supplemented": bool(snap.meta.get("supplemented")),
        "snapshot_supplements": snap.meta.get("supplements") or [],
    })
    return replace(inputs, source=_SNAPSHOT_SOURCE, evidence=evidence)
_TREND_LABELS = {"up": "上升", "down": "下降", "stable": "平稳", "unknown": "未知"}
_CONFIDENCE_LABELS = {"high": "高", "medium": "中", "low": "低"}


def _build_supply_inputs(
    services: dict[str, Any],
    source: str,
    *,
    sku: str,
    as_of: Any,
    budget: float,
    safety: int = 0,
    include_shipments: bool = False,
    use_forecast: bool = False,
) -> Any:
    activities_file = services["settings"].activities_file
    if source.startswith(_SNAPSHOT_SOURCE_PREFIX):
        info = find_snapshot(sku=sku, as_of=as_of)
        if info is None:
            raise ValueError(
                f"未找到本地 ERP 快照：{sku} @ {as_of}；请先运行 "
                f"python scripts/pull_erp_snapshot.py --sku {sku} --as-of {as_of}"
            )
        snap = LocalErpSnapshot.from_file(info["path"])
        inputs = build_erp_inputs(
            snap, sku=snap.sku, as_of=snap.as_of, budget_limit=budget,
            safety_days_override=int(safety) or None, include_shipments=include_shipments,
            use_forecast=use_forecast, activities_file=activities_file,
        )
        return _tag_snapshot_inputs(inputs, snap, info)
    return build_erp_inputs(
        services["adapter"], sku=sku, as_of=as_of, budget_limit=budget,
        safety_days_override=int(safety) or None, include_shipments=include_shipments,
        use_forecast=use_forecast, activities_file=activities_file,
    )


def _render_forecast_summary(forecast: Any) -> None:
    if forecast is None:
        return
    st.markdown("#### 销量预测（确定性基线，不训练 ML）")
    if not forecast.ok:
        st.warning(f"销量预测未知：{forecast.reason or '数据不足'}")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("预测基线（件/天）", "未知" if forecast.baseline_daily is None else str(forecast.baseline_daily))
    c2.metric("趋势", _TREND_LABELS.get(forecast.trend, forecast.trend))
    c3.metric("置信度", _CONFIDENCE_LABELS.get(forecast.confidence, forecast.confidence))
    if forecast.low_daily is not None and forecast.high_daily is not None:
        interval = f"{forecast.low_daily} ~ {forecast.high_daily}"
        if forecast.half_width_pct is not None:
            interval += f"（±{forecast.half_width_pct}%）"
    else:
        interval = "未知"
    c4.metric("预测区间（件/天）", interval)
    wrows = [
        {
            "窗口": f"短窗口 {forecast.short_window_days}d" if forecast.short_window_days else "短窗口（≤7d）",
            "净销量（件）": "未知" if forecast.short_units is None else str(forecast.short_units),
            "日均（件/天）": "未知" if forecast.rate_short is None else str(forecast.rate_short),
        },
        {
            "窗口": f"长窗口 {forecast.long_window_days}d" if forecast.long_window_days else "长窗口",
            "净销量（件）": "未知" if forecast.long_units is None else str(forecast.long_units),
            "日均（件/天）": "未知" if forecast.rate_long is None else str(forecast.rate_long),
        },
    ]
    st.dataframe(pd.DataFrame(wrows), hide_index=True, width="stretch")
    if forecast.anomalies_status == "ok":
        if forecast.anomalies:
            arows = [
                {
                    "疑似类型": "断货" if a.kind == "suspected_stockout" else "促销峰值",
                    "日期": a.start if a.start == a.end else f"{a.start} ~ {a.end}",
                    "表现": a.value,
                    "说明": a.note,
                }
                for a in forecast.anomalies
            ]
            st.dataframe(pd.DataFrame(arows), hide_index=True, width="stretch")
        else:
            st.caption("逐日序列未发现连续 ≥3 天 0 销量或 >3×中位数的疑似异常。")
    else:
        st.caption("未提供逐日序列：不做疑似断货/促销峰值标注（窗口聚合无法区分）。")
    with st.expander("预测假设与限制（只解释、不改变数字）", expanded=False):
        st.markdown("**假设口径**")
        for item in forecast.assumptions:
            st.markdown(f"- {item}")
        st.markdown("**限制**")
        for item in forecast.limitations:
            st.markdown(f"- {item}")


def _render_replenishment_tab(services: dict[str, Any], spec: dict[str, Any]) -> None:
    """场景 1：补货数量决策（§7.2.1 / FR-019~023）。"""
    settings = services["settings"]
    st.caption("场景 1 · 补货数量决策（FR-019~023）：确定性计算 → 停止条件 → 审批路由；遇阻即停、不擅自减量。")
    source = st.radio("数据源", options=_SUPPLY_SOURCE_OPTIONS, key="repl-source", horizontal=True, label_visibility="collapsed")
    snapshot_info = None
    c1, c2, c3 = st.columns(3)
    if source.startswith(_SNAPSHOT_SOURCE_PREFIX):
        with c1:
            snapshot_info = _pick_snapshot("repl-snapshot")
        sku = snapshot_info["sku"] if snapshot_info else _DEFAULT_SKU
        as_of = date.fromisoformat(snapshot_info["as_of"]) if snapshot_info else _DEFAULT_AS_OF
        with c2:
            st.date_input(
                "观察日（快照自带）", key="repl-as-of-snapshot", value=as_of, disabled=True,
                help="当前离线快照生成时使用的观察日（as_of），取自快照 meta，不可修改；如需其他日期请先拉取对应日期的快照。",
            )
    else:
        with c1:
            sku = st.text_input(
                "SKU", key="repl-sku", value=_DEFAULT_SKU,
                help="要计算补货的 ERP 商品 SKU，如 TEE-RD-S。系统按该 SKU 读取商品主数据、补货规则、库存、近 30 天销量、供应商报价与促销日历。",
            )
        with c2:
            as_of = st.date_input(
                "观察日", key="repl-as-of", value=_DEFAULT_AS_OF,
                help="计算补货的基准日期：销量取该日前 30 天窗口，报价有效期与活动日历窗口也按该日判断。回看历史时改用历史日期。",
            )
    with c3:
        budget = st.number_input(
            "预算 CNY", key="repl-budget", value=float(_DEFAULT_BUDGET), min_value=0.0, step=1000.0,
            help="本次补货可动用的人民币预算上限（货值 = 建议数量 × 采购单价）。货值超过预算时按规则受控停止（budget_conflict），不会擅自减量。",
        )
    if snapshot_info is not None:
        _render_snapshot_caption(snapshot_info)
    c4, _ = st.columns([2, 1])
    with c4:
        idempotency_key = st.text_input(
            "幂等键（留空按 SKU+观察日生成）",
            key="repl-idem",
            value="",
            help="留空时自动生成 PO-<SKU>-<观察日>；同键重复运行会复用既有运行，不重复建单/送审。需要重新走审批时请改幂等键。",
        )

    role = "planner"
    autonomy = "semi"
    use_forecast = False
    include_shipments = False
    safety = 0
    with st.expander("高级选项（运行角色 / 自治档 / 预测基线 / 安全天数）", expanded=False):
        r1, r2 = st.columns(2)
        with r1:
            role = st.selectbox(
                "运行角色（RBAC）",
                options=["planner", "buyer", "viewer"],
                key="repl-role",
                help="本次运行以哪个角色执行并记入审计账本：planner=可运行+可续跑；buyer=可运行、不可续跑；viewer=只读，运行会被拒绝。审批在「3. 采购执行」用独立的审批角色（审批/执行分离）。",
            )
        with r2:
            autonomy = st.selectbox(
                "自治档（策略矩阵）",
                options=["semi", "autonomous", "assist"],
                key="repl-autonomy",
                help="控制写操作的策略判定：assist=拒绝所有写操作（运行停在 policy_deny）；semi=按风险等级走审批；autonomous=低风险自动、中高风险审批。采购单不可撤销，semi/autonomous 均强制审批，仅判定说明不同。",
            )
        st.caption(
            "运行角色决定谁可以运行/续跑（RBAC）；自治档决定写操作走自动还是审批（策略矩阵）。"
            "采购单为不可撤销写操作：assist 会被拒绝，semi / autonomous 均进入审批。"
        )
        use_forecast = st.checkbox(
            "目标库存使用销量预测基线", key="repl-use-forecast",
            help="勾选后用销量预测基线（日均销量）代替近 30 天实际销量均值计算目标库存；预测为确定性基线口径，不调用 LLM 编造数值。",
        )
        if source.startswith("真实 ERP"):
            safety = st.number_input(
                "安全天数（0 = 按 ERP）", key="repl-safety", value=0, min_value=0, step=1,
                help="安全库存天数：目标库存 = 日均销量 × (采购交期 lead_days + 安全天数)。0 表示按 ERP /replenishment 商品配置的 safety_days，仅当此处填写正数时才覆盖该值并记入证据 safety_days_source=参数覆盖。",
            )
            include_shipments = st.checkbox(
                "尝试在途扫描（保守不抵扣）", key="repl-include-shipments",
                help="是否扫描 /shipments 中预计在采购交期前到达的在途数量并从缺口扣除。当前 ERP 在途数据无 SKU 粒度数量，默认保守不抵扣（避免高估在途导致少补货）。",
            )
            if not settings.erp_credentials_ready():
                st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")

    if st.button("运行补货决策", key="repl-run"):
        with st.spinner("正在按确定性规则计算..."):
            try:
                inputs = _build_supply_inputs(
                    services, source, sku=sku, as_of=as_of, budget=budget, safety=safety,
                    include_shipments=include_shipments, use_forecast=use_forecast,
                )
                st.session_state["repl_run"] = services["agent"].run(
                    inputs, role=role, autonomy=autonomy,
                    idempotency_key=idempotency_key.strip() or None,
                )
            except Exception as exc:  # noqa: BLE001 - 展示可读错误
                hint = None
                if isinstance(exc, ERPAuthError):
                    hint = "请检查 ERP_APP_ID / ERP_APP_SECRET。"
                elif isinstance(exc, ERPTransportError):
                    hint = "请检查网络与 ERP_VERIFY_SSL=false。"
                st.error(f"{type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret, settings.llm_api_key))}")
                if hint:
                    st.caption(hint)

    _render_decision_details(services)

    with st.expander("依赖的 ERP 接口契约（只读）", expanded=False):
        for key in spec["contracts"]:
            contract = get_contract(key)
            note = f"；{'；'.join(contract.notes)}" if contract.notes else ""
            st.markdown(f"- `{contract.method} {contract.path}`（{contract.name}）{note}")


def _render_forecast_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.markdown("#### 销量预测（确定性 7d/30d 基线）")
    st.caption("仅作补货目标库存与可售天数参考，不直接下单；样本不足返回未知，不编造数值。")
    source = st.radio("数据源", options=_SUPPLY_SOURCE_OPTIONS, key="fc-source", horizontal=True)
    snapshot_info = None
    c1, c2, c3 = st.columns(3)
    if source.startswith(_SNAPSHOT_SOURCE_PREFIX):
        with c1:
            snapshot_info = _pick_snapshot("fc-snapshot")
        sku = snapshot_info["sku"] if snapshot_info else _DEFAULT_SKU
        as_of = date.fromisoformat(snapshot_info["as_of"]) if snapshot_info else _DEFAULT_AS_OF
        with c2:
            st.date_input("观察日（快照自带）", key="fc-as-of-snapshot", value=as_of, disabled=True)
    else:
        with c1:
            sku = st.text_input("SKU", key="fc-sku", value=_DEFAULT_SKU)
        with c2:
            as_of = st.date_input("观察日 (as_of)", key="fc-as-of", value=_DEFAULT_AS_OF)
    with c3:
        budget = st.number_input("预算 CNY（构建输入用）", key="fc-budget", value=float(_DEFAULT_BUDGET), min_value=0.0, step=1000.0)
    if snapshot_info is not None:
        _render_snapshot_caption(snapshot_info)
    safety = 0
    if source.startswith("真实 ERP"):
        safety = st.number_input("安全天数（0 = 按 ERP /replenishment）", key="fc-safety", value=0, min_value=0, step=1)
        if not settings.erp_credentials_ready():
            st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")

    if st.button("运行销量预测（确定性基线）", key="fc-run"):
        with st.spinner("正在聚合 7d/30d 销量窗口并计算预测..."):
            try:
                inputs = _build_supply_inputs(
                    services, source, sku=sku, as_of=as_of, budget=budget, safety=safety,
                )
                fc = forecast_sales(inputs.sales_windows, daily_units=inputs.daily_units)
                st.session_state["supply_forecast"] = {
                    "forecast": fc,
                    "sku": inputs.sku,
                    "as_of": inputs.as_of.isoformat(),
                    "source": inputs.source,
                    "evidence": dict(inputs.evidence),
                    "explanation": explain_forecast(fc),
                }
            except Exception as exc:  # noqa: BLE001
                hint = None
                if isinstance(exc, ERPAuthError):
                    hint = "请检查 ERP_APP_ID / ERP_APP_SECRET。"
                elif isinstance(exc, ERPTransportError):
                    hint = "请检查网络与 ERP_VERIFY_SSL=false。"
                st.error(f"{type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret, settings.llm_api_key))}")
                if hint:
                    st.caption(hint)

    state = st.session_state.get("supply_forecast")
    if state:
        st.divider()
        st.caption(f"SKU {state['sku']} @ {state['as_of']} · 数据源 {state['source']}")
        _render_forecast_summary(state["forecast"])
        st.info(state["explanation"])
        with st.expander("数据来源与口径证据", expanded=False):
            st.json(state["evidence"], expanded=False)


_ACTION_LABELS = {
    "replenish": "补货评估",
    "clearance": "清库/促销评估",
    "transfer": "调拨/补发 FBA 评估",
    "verify_aging": "账龄取证",
}
_PRIORITY_LABELS = {"high": "高", "medium": "中", "low": "低"}


def _num_or_unknown(value: Any, suffix: str = "") -> str:
    return "未知" if value is None else f"{value}{suffix}"


def _render_inventory_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.markdown("#### 库存优化（只读分析 + 只建议）")
    st.caption("库存结构、账龄分桶、周转与建议；待核对库龄单列，缺数据即显示未知。")
    source = st.radio(
        "数据源",
        options=_SUPPLY_SOURCE_OPTIONS,
        key="inv-source", horizontal=True,
    )
    snapshot_info = None
    c1, c2, c3 = st.columns(3)
    if source.startswith(_SNAPSHOT_SOURCE_PREFIX):
        with c1:
            snapshot_info = _pick_snapshot("inv-snapshot")
        sku = snapshot_info["sku"] if snapshot_info else _DEFAULT_SKU
        as_of = date.fromisoformat(snapshot_info["as_of"]) if snapshot_info else date(2026, 12, 29)
        with c2:
            st.date_input("观察日（快照自带）", key="inv-as-of-snapshot", value=as_of, disabled=True)
    else:
        with c1:
            sku = st.text_input("SKU", key="inv-sku", value=_DEFAULT_SKU)
        with c2:
            as_of = st.date_input("观察日 (as_of)", key="inv-as-of", value=_DEFAULT_AS_OF)
    with c3:
        safety = 0
        if source.startswith("真实 ERP"):
            safety = st.number_input(
                "安全天数（0 = 按 ERP /replenishment）", key="inv-safety", value=0, min_value=0, step=1,
                help="安全库存天数覆盖值：0 表示按 ERP /replenishment 的 safety_days；填正数时用该值覆盖并记入证据。用于计算安全库存与建议补货触发点。",
            )
    if snapshot_info is not None:
        _render_snapshot_caption(snapshot_info)
    if source.startswith("真实 ERP") and not settings.erp_credentials_ready():
        st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")

    if st.button("运行库存优化分析（只读，不执行动作）", key="inv-run"):
        with st.spinner("正在读取库存、账龄与销量并计算..."):
            try:
                if source.startswith(_SNAPSHOT_SOURCE_PREFIX):
                    if snapshot_info is None:
                        raise ValueError(
                            "未找到本地 ERP 快照：请先运行 python scripts/pull_erp_snapshot.py --sku <SKU> --as-of <YYYY-MM-DD>"
                        )
                    snap = LocalErpSnapshot.from_file(snapshot_info["path"])
                    inputs = build_erp_inventory_inputs(
                        snap, sku=snap.sku, as_of=snap.as_of, safety_days_override=int(safety) or None,
                    )
                    inputs = _tag_snapshot_inputs(inputs, snap, snapshot_info)
                else:
                    inputs = build_erp_inventory_inputs(
                        services["adapter"], sku=sku, as_of=as_of, safety_days_override=int(safety) or None,
                    )
                st.session_state["supply_inventory"] = {
                    "result": run_inventory_optimization(inputs),
                    "evidence": dict(inputs.evidence),
                    "source": inputs.source,
                    "sku": inputs.sku,
                    "as_of": inputs.as_of.isoformat(),
                }
            except Exception as exc:  # noqa: BLE001
                hint = None
                if isinstance(exc, ERPAuthError):
                    hint = "请检查 ERP_APP_ID / ERP_APP_SECRET。"
                elif isinstance(exc, ERPTransportError):
                    hint = "请检查网络与 ERP_VERIFY_SSL=false。"
                st.error(f"{type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret, settings.llm_api_key))}")
                if hint:
                    st.caption(hint)

    state = st.session_state.get("supply_inventory")
    if not state:
        return
    result = state["result"]
    st.divider()
    st.caption(f"SKU {state['sku']} @ {state['as_of']} · 数据源 {state['source']}")
    st.warning("以下仅为库存分析与建议：不改库存、不改价、不创建调拨/清仓/采购单，全部需人工确认。")

    s = result.structure
    t = result.turnover
    a = result.aging
    r1 = st.columns(4)
    r1[0].metric("可售库存（件）", _num_or_unknown(s.sellable))
    r1[1].metric("日均销量（件/天，预测基线）", _num_or_unknown(t.daily_sales),
                 f"来源 {t.daily_sales_source}" if t.daily_sales is not None else None)
    r1[2].metric("可售天数", _num_or_unknown(t.days_of_supply))
    r1[3].metric("年化周转（次）", _num_or_unknown(t.annual_turnover))
    r2 = st.columns(4)
    r2[0].metric("库存资金占用（CNY）", _num_or_unknown(t.inventory_value))
    r2[1].metric("滞销 ≥91 天（件）", _num_or_unknown(a.slow_moving_quantity if a.status == "ok" else None))
    r2[2].metric("滞销金额 ≥91 天（CNY）", _num_or_unknown(t.slow_moving_value))
    r2[3].metric("待核对库龄（批）", str(a.unknown_batches) if a.status == "ok" else "未知")
    if t.note:
        st.caption(f"周转说明：{t.note}")
    st.info(result.explanation)

    st.markdown("##### 库存结构（按仓库 / 范围）")
    if s.rows:
        st.dataframe(
            pd.DataFrame([
                {
                    "仓库": r.warehouse_name,
                    "范围": "FBA" if r.scope == "fba" else "本地",
                    "账面数量": "未知" if r.quantity is None else str(r.quantity),
                    "可售": "未知" if r.available is None else str(r.available),
                    "预留": "未知" if r.reserved is None else str(r.reserved),
                    "次品": _num_or_unknown(r.defective),
                    "其他不可用": _num_or_unknown(r.unavailable_other),
                    "不可用合计": _num_or_unknown(r.unavailable),
                }
                for r in s.rows
            ]),
            hide_index=True, width="stretch",
        )
    else:
        st.caption("未读取到库存行。")

    st.markdown("##### 账龄分桶（/inventory-aging）")
    if a.status == "ok":
        arows = [
            {
                "账龄桶": b.bucket,
                "批次数": b.batches,
                "数量": str(b.quantity),
                "可售": str(b.available),
                "占已核实数量%": "未知" if b.share_pct is None else str(b.share_pct),
            }
            for b in a.buckets
        ]
        if a.unknown_batches:
            arows.append({
                "账龄桶": "待核对（未知，不计入滞销）",
                "批次数": a.unknown_batches,
                "数量": str(a.unknown_quantity),
                "可售": str(a.unknown_available),
                "占已核实数量%": "—",
            })
        st.dataframe(pd.DataFrame(arows), hide_index=True, width="stretch")
        cap = (
            f"已核实 {a.known_batches} 批 / {a.known_quantity} 件；待核对 {a.unknown_batches} 批 / "
            f"{a.unknown_quantity} 件（占总数量 {a.unknown_share_pct if a.unknown_share_pct is not None else '未知'}%）；"
            f"滞销（≥91 天）{a.slow_moving_quantity} 件，其中 >180 天 {a.clearance_quantity} 件。"
        )
        st.caption(cap)
        if a.unknown_reasons:
            with st.expander("待核对批次与原因（不计入滞销）", expanded=False):
                for reason in a.unknown_reasons:
                    st.markdown(f"- {reason}")
        if a.truncated:
            st.warning("账龄仅取分页上限批次（服务端 limit 上限 100），其余批次未纳入本次汇总。")
    else:
        st.warning(f"账龄：{a.note or '未知'}（不判定滞销/新品，不按 0 天处理）")

    st.markdown("##### 建议（只建议，全部需人工确认）")
    if result.suggestions:
        st.dataframe(
            pd.DataFrame([
                {
                    "优先级": _PRIORITY_LABELS.get(x.priority, x.priority),
                    "建议": _ACTION_LABELS.get(x.action, x.action),
                    "标题": x.title,
                    "原因": x.reason,
                    "依据": x.evidence,
                    "需人工确认": "是",
                    "自动执行": "否",
                }
                for x in result.suggestions
            ]),
            hide_index=True, width="stretch",
        )
    else:
        st.caption("未触发补货/清库/调拨/账龄取证建议。")

    with st.expander("数据缺口与取证清单", expanded=bool(result.data_gaps)):
        if result.data_gaps:
            for gap in result.data_gaps:
                st.markdown(f"- {gap}")
        else:
            st.caption("无数据缺口。")
        if result.evidence_requests:
            st.markdown("**取证清单**")
            for item in result.evidence_requests:
                st.markdown(f"- {item}")
    with st.expander("分析假设与限制", expanded=False):
        for item in result.assumptions:
            st.markdown(f"- {item}")
        for item in result.limitations:
            st.markdown(f"- 限制：{item}")
    with st.expander("数据来源与口径证据", expanded=False):
        st.json(state["evidence"], expanded=False)


def _split_names(text: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in text.replace("，", ",").split(",") if part.strip())


def _render_audit_tab(services: dict[str, Any]) -> None:
    ledger = services["ledger"]
    st.markdown("#### 审计看板（FR-040）")
    all_records = ledger.all_records()
    if not all_records:
        st.caption("动作账本暂无记录：先在「1. 补货决策」运行一次。")
    actions = sorted({r.action_type for r in all_records})
    risks = sorted({r.risk_level for r in all_records})
    results = sorted({r.result for r in all_records})
    versions = sorted({r.policy_version for r in all_records})

    c1, c2, c3 = st.columns(3)
    f_action = c1.selectbox("动作类型", ["全部", *actions], key="audit-action")
    f_risk = c2.selectbox("风险等级", ["全部", *risks], key="audit-risk")
    f_result = c3.selectbox("结果", ["全部", *results], key="audit-result")
    c4, c5, c6 = st.columns(3)
    f_target = c4.text_input("对象（精确匹配，留空=全部）", key="audit-target")
    f_version = c5.selectbox("策略版本", ["全部", *versions], key="audit-version")
    use_time = c6.checkbox("按时间过滤（UTC 日期）", key="audit-use-time")
    created_from = created_to = None
    if use_time:
        default_from = date.today() - timedelta(days=7)
        picked = st.date_input(
            "时间范围（UTC，起止日期）", value=(default_from, date.today()), key="audit-range",
        )
        if isinstance(picked, (tuple, list)) and len(picked) == 2:
            d0, d1 = picked
            created_from = datetime.combine(d0, time.min, tzinfo=timezone.utc)
            created_to = datetime.combine(d1, time.max, tzinfo=timezone.utc)

    kwargs: dict[str, Any] = {
        "action_type": None if f_action == "全部" else f_action,
        "risk_level": None if f_risk == "全部" else f_risk,
        "result": None if f_result == "全部" else f_result,
        "policy_version": None if f_version == "全部" else f_version,
        "target": f_target.strip() or None,
        "created_from": created_from,
        "created_to": created_to,
    }
    agg = ledger.aggregate(**kwargs)
    filtered = ledger.list_records(**kwargs)
    m1, m2, m3 = st.columns(3)
    total_all = len(all_records)
    hit = len(filtered)
    ratio = "—" if total_all == 0 else f"{hit / total_all * 100:.1f}%"
    m2.metric("筛选命中", f"{hit}/{total_all}", ratio)
    m1.metric("命中记录", hit)
    m3.metric("结果分类数 / 风险分类数", f"{len(agg['by_result'])} / {len(agg['by_risk'])}")
    if agg["by_result"] or agg["by_risk"]:
        by_result_rows = [{"结果": k, "计数": v} for k, v in sorted(agg["by_result"].items())]
        by_risk_rows = [{"风险等级": k, "计数": v} for k, v in sorted(agg["by_risk"].items())]
        t1, t2 = st.columns(2)
        with t1:
            st.markdown("**按结果计数**")
            st.dataframe(pd.DataFrame(by_result_rows), hide_index=True, width="stretch")
        with t2:
            st.markdown("**按风险等级计数**")
            st.dataframe(pd.DataFrame(by_risk_rows), hide_index=True, width="stretch")
    if filtered:
        st.dataframe(
            pd.DataFrame([
                {
                    "记录": r.record_id,
                    "动作": r.action_type,
                    "对象": r.target,
                    "风险": r.risk_level,
                    "结果": r.result,
                    "审批引用": r.approval_ref or "—",
                    "幂等键": r.idempotency_key or "—",
                    "策略版本": r.policy_version,
                    "执行角色": r.actor or "—",
                    "金额": "未知" if r.amount is None else str(r.amount),
                    "时间(UTC)": r.created_at.isoformat(timespec="seconds"),
                    "明细": json.dumps(dict(r.detail), ensure_ascii=False, default=str),
                }
                for r in filtered
            ]),
            hide_index=True, width="stretch",
        )
    elif all_records:
        st.caption("当前过滤条件下无记录。")

    st.divider()
    st.markdown("#### 策略版本管理（FR-039：登记 / 激活 / 回滚 / 跨版本复算）")
    registry = services["agent"].policy_registry
    st.caption("策略版本注册表持久化到 data/state/policies.json（重启保留版本与激活版本）；登记/激活/回滚自动追加动作账本（action_type=policy_version）；跨版本复算不修改历史记录。")
    with st.expander("登记新策略版本", expanded=False):
        v_name = st.text_input("版本号", key="pol-version", value="v2")
        p1, p2 = st.columns(2)
        auto_below = p1.number_input("auto 阈值（< 该值 auto）", key="pol-auto", value=10000.0, min_value=1.0, step=1000.0)
        multi_above = p2.number_input("multi 阈值（> 该值 multi_approval）", key="pol-multi", value=500000.0, min_value=1.0, step=10000.0)
        appr_approval = st.text_input("approval 审批链（逗号分隔）", key="pol-appr1", value="采购经理")
        appr_multi = st.text_input("multi 审批链（逗号分隔）", key="pol-appr2", value="采购经理,财务,负责人")
        if st.button("登记版本（不自动激活）", key="pol-register"):
            try:
                approval_chain = _split_names(appr_approval)
                multi_chain = _split_names(appr_multi)
                if not approval_chain or not multi_chain:
                    raise ValueError("审批链不能为空")
                policy = PolicyVersion(
                    version=v_name.strip(),
                    auto_below=Decimal(str(auto_below)),
                    multi_above=Decimal(str(multi_above)),
                    approvers_approval=approval_chain,
                    approvers_multi=multi_chain,
                )
                registry.register(policy, activate=False)
                st.success(f"已登记策略版本 {policy.version}（未激活）")
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")

    version_names = list(registry.versions())
    a1, a2 = st.columns([2, 1])
    with a1:
        target_version = st.selectbox(
            "选择版本", options=version_names,
            index=version_names.index(registry.active_version), key="pol-target",
        )
    with a2:
        st.markdown("&nbsp;")
        if st.button("激活 / 回滚到该版本", key="pol-activate"):
            try:
                registry.activate(target_version)
                st.success(f"当前激活策略版本：{registry.active_version}")
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")
    st.dataframe(
        pd.DataFrame([
            {
                "策略版本": v,
                "是否激活": "是" if v == registry.active_version else "",
                "auto 阈值": str(registry.get(v).auto_below),
                "multi 阈值": str(registry.get(v).multi_above),
                "approval 审批链": "、".join(registry.get(v).approvers_approval),
                "multi 审批链": "、".join(registry.get(v).approvers_multi),
            }
            for v in registry.versions()
        ]),
        hide_index=True, width="stretch",
    )

    st.markdown("##### 跨版本复算（同一金额在不同版本下的风险档与审批链）")
    amount = st.number_input("货值金额（CNY）", key="pol-amount", value=2808.0, min_value=0.0, step=1000.0)
    recompute_rows = []
    for v in registry.versions():
        assessment = registry.classify(amount, v)
        recompute_rows.append({
            "策略版本": v,
            "是否激活": "是" if v == registry.active_version else "",
            "金额": str(assessment.amount),
            "风险等级": assessment.risk_level.value,
            "审批路由": assessment.route.value,
            "审批链": "、".join(assessment.approvers) or "无",
        })
    st.dataframe(pd.DataFrame(recompute_rows), hide_index=True, width="stretch")


def _render_procurement_plan_tab(services: dict[str, Any]) -> None:
    """场景 2：采购计划（供应商选择）（§7.2.2 / FR-024~026）。"""
    settings = services["settings"]
    st.caption("场景 2 · 采购计划（FR-024~026）：合规过滤 → 四维加权评分 → 推荐供应商；只出计划、不建 PO。")
    source = st.radio("数据源", options=_SUPPLY_SOURCE_OPTIONS, key="plan-source", horizontal=True, label_visibility="collapsed")
    snapshot_info = None
    c1, c2, c3 = st.columns(3)
    if source.startswith(_SNAPSHOT_SOURCE_PREFIX):
        with c1:
            snapshot_info = _pick_snapshot("plan-snapshot")
        sku = snapshot_info["sku"] if snapshot_info else _DEFAULT_SKU
        as_of = date.fromisoformat(snapshot_info["as_of"]) if snapshot_info else _DEFAULT_AS_OF
        with c2:
            st.date_input("观察日（快照自带）", key="plan-as-of-snapshot", value=as_of, disabled=True)
    else:
        with c1:
            sku = st.text_input("SKU", key="plan-sku", value=_DEFAULT_SKU)
        with c2:
            as_of = st.date_input("观察日", key="plan-as-of", value=_DEFAULT_AS_OF)
    with c3:
        qty = st.number_input("需求数量（0 = 带入场景 1）", key="plan-qty", value=0, min_value=0, step=10)
    if snapshot_info is not None:
        _render_snapshot_caption(snapshot_info)
    safety = 0
    with st.expander("高级选项", expanded=False):
        if source.startswith("真实 ERP"):
            safety = st.number_input("安全天数（0 = 按 ERP）", key="plan-safety", value=0, min_value=0, step=1)
            if not settings.erp_credentials_ready():
                st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")

    if st.button("生成采购计划", key="plan-run"):
        with st.spinner("正在读取候选供应商并计算加权评分..."):
            try:
                inputs = _build_supply_inputs(
                    services, source, sku=sku, as_of=as_of,
                    budget=float(_DEFAULT_BUDGET), safety=safety,
                )
                demand = int(qty)
                demand_source = "手动输入需求数量"
                if demand <= 0:
                    prior = st.session_state.get("repl_run")
                    if prior is not None and prior.sku == sku and (prior.decision_metrics or {}).get("suggested_qty"):
                        demand = int(prior.decision_metrics["suggested_qty"])
                        demand_source = f"场景 1 补货建议量（run_id={prior.run_id}）"
                    else:
                        st.session_state.pop("supply_plan", None)
                        st.error("需求数量未知：请先在场景 1 运行补货数量决策，或填写需求数量（不编造数量）。")
                        return
                selection = select_supplier(inputs.offers)
                if selection.status == "STOPPED":
                    st.error(f"已停止（{selection.stop_code} · {_stop_hint(selection.stop_code)}）：{selection.stop_message}")
                    st.session_state["supply_plan"] = {"selection": selection, "qty": demand, "sku": sku, "as_of": as_of}
                    return
                winner = selection.recommended
                assert winner is not None
                cargo_value = Decimal(demand) * winner.price
                assessment = services["agent"].policy_registry.classify(cargo_value)
                eta = as_of + timedelta(days=int(winner.lead_days))
                st.session_state["supply_plan"] = {
                    "selection": selection,
                    "qty": demand,
                    "qty_source": demand_source,
                    "sku": sku,
                    "as_of": as_of,
                    "cargo_value": cargo_value,
                    "assessment": assessment,
                    "eta": eta,
                    "source": inputs.source,
                    "evidence": dict(inputs.evidence),
                }
            except Exception as exc:  # noqa: BLE001 - 展示可读错误
                st.error(f"{type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret, settings.llm_api_key))}")

    plan = st.session_state.get("supply_plan")
    if plan is None:
        prior = st.session_state.get("repl_run")
        if prior is not None and prior.supplier_selection and prior.supplier_selection.ranked:
            st.info("场景 1 运行已产出供应商评分，点击「生成采购计划」可确认数量并生成采购计划（不创建 PO）。")
            _render_supplier_score_table(prior.supplier_selection)
        else:
            st.info("尚未生成采购计划：填写需求数量（或先运行场景 1 补货数量决策）后点击上方按钮。")
        return

    selection = plan["selection"]
    st.divider()
    st.markdown("#### 供应商合规过滤与加权评分（FR-024 / FR-025）")
    _render_supplier_score_table(selection)

    if selection.status == "STOPPED":
        return

    winner = selection.recommended
    assessment = plan["assessment"]
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("需求数量", f"{plan['qty']} 件", plan.get("qty_source"))
    p2.metric("推荐供应商", f"{winner.supplier_code}（{winner.composite_score} 分）")
    p3.metric("采购货值", f"¥{plan['cargo_value']}")
    p4.metric("审批路由", assessment.route.value, f"风险 {assessment.risk_level.value} · 策略 {assessment.policy_version}")

    st.markdown("#### 采购计划与推荐理由（FR-026）")
    st.dataframe(
        pd.DataFrame([{
            "SKU": plan["sku"],
            "推荐供应商": winner.supplier_code,
            "名称": winner.supplier_name,
            "数量": plan["qty"],
            "单价": str(winner.price),
            "货值(CNY)": str(plan["cargo_value"]),
            "ETA": plan["eta"].isoformat(),
            "审批路由": assessment.route.value,
        }]),
        hide_index=True, width="stretch",
    )
    for reason in selection.reasons:
        st.markdown(f"- {reason}")
    with st.expander("口径说明与证据", expanded=False):
        st.caption(
            "货值 = 需求数量 × 推荐供应商报价（与场景 1 标准成本口径不同）；"
            "审批路由按货值分级，采购单不可撤销、控制面必然审批，付款始终 deny。"
        )
        st.json({
            "数量来源": plan.get("qty_source", "—"),
            "MOQ": winner.moq, "交期(天)": winner.lead_days,
            "质量备注": winner.quality_note or "—",
            "审批链": "、".join(assessment.approvers) or "无",
            "策略版本": assessment.policy_version,
            "evidence": plan["evidence"],
        }, expanded=False)


def _render_purchase_execution_tab(services: dict[str, Any]) -> None:
    """场景 3：采购执行（下单与审批）（§7.2.3 / FR-027~033、FR-038）。"""
    st.caption("场景 3 · 采购执行（FR-027~033、FR-038）：PO 草稿 → 控制面判定 → 审批 → 写回 + 到货跟踪。")
    run = st.session_state.get("repl_run")
    if run is None:
        checkpoints = services["agent"].checkpoints.list()
        st.info("当前会话尚无采购执行运行：请先在场景 1 运行补货数量决策，或从检查点载入最近一次运行。")
        if checkpoints:
            checkpoints.sort(key=lambda cp: str(cp.updated_at or ""), reverse=True)
            st.dataframe(
                pd.DataFrame([{
                    "run_id": cp.run_id,
                    "SKU": cp.run.sku,
                    "状态": cp.run.status,
                    "审批单": cp.run.approval.request_id if cp.run.approval else "—",
                    "更新时间（北京时间）": _to_beijing_time(cp.updated_at),
                } for cp in checkpoints[:10]]),
                hide_index=True, width="stretch",
            )
            if st.button("载入最近检查点运行", key="exec-load-latest"):
                st.session_state["repl_run"] = checkpoints[0].run
                st.rerun()
        return

    m = run.decision_metrics or {}
    policy = (run.policy_result or {}) if not hasattr(run.policy_result, "decision") else run.policy_result
    if hasattr(policy, "decision"):
        policy_rows = [{
            "货值(CNY)": m.get("cargo_value", "未知"),
            "审批路由（FR-023）": m.get("approval_route", "未知"),
            "策略判定（FR-031）": getattr(policy.decision, "value", str(policy.decision)),
            "所需审批人": "、".join(policy.approvers) or "无",
        }]
    else:
        policy_rows = [{
            "货值(CNY)": m.get("cargo_value", "未知"),
            "审批路由（FR-023）": m.get("approval_route", "未知"),
            "策略判定（FR-031）": m.get("policy_decision", "未知"),
            "所需审批人": "、".join(m.get("required_approvers") or []) or "无",
        }]
    st.dataframe(pd.DataFrame(policy_rows), hide_index=True, width="stretch")
    st.caption("审批路由按货值分级；采购单必然审批，付款始终 deny。")
    _render_execution_details(services)


def _render_closure_tab(services: dict[str, Any]) -> None:
    """场景 4：端到端闭环与断点恢复（§7.2.4 / FR-034~037）。"""
    settings = services["settings"]
    agent = services["agent"]
    st.caption("场景 4 · 端到端闭环（FR-034~037）：一键跑通、停止/失败短路落检查点、审批后续跑。")
    st.caption(
        f"复用场景 1 输入：SKU={st.session_state.get('repl-sku', _DEFAULT_SKU)} · "
        f"观察日={st.session_state.get('repl-as-of', _DEFAULT_AS_OF)} · "
        f"数据源={st.session_state.get('repl-source', _SUPPLY_SOURCE_OPTIONS[0])}"
    )
    if st.button("一键跑通", key="e2e-run"):
        with st.spinner("正在按检查点编排全链路..."):
            try:
                inputs = _build_supply_inputs(
                    services,
                    st.session_state.get("repl-source", _SUPPLY_SOURCE_OPTIONS[0]),
                    sku=st.session_state.get("repl-sku", _DEFAULT_SKU),
                    as_of=st.session_state.get("repl-as-of", _DEFAULT_AS_OF),
                    budget=float(st.session_state.get("repl-budget", _DEFAULT_BUDGET)),
                    safety=int(st.session_state.get("repl-safety", 0) or 0),
                    include_shipments=bool(st.session_state.get("repl-include-shipments", False)),
                    use_forecast=bool(st.session_state.get("repl-use-forecast", False)),
                )
                st.session_state["repl_run"] = agent.run(
                    inputs,
                    role=st.session_state.get("repl-role", "planner"),
                    autonomy=st.session_state.get("repl-autonomy", "semi"),
                    idempotency_key=(st.session_state.get("repl-idem") or "").strip() or None,
                )
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {scrub(str(exc), secrets=(settings.erp_app_secret, settings.llm_api_key))}")

    run = st.session_state.get("repl_run")
    if run is not None:
        st.divider()
        st.markdown("#### 环节状态（FR-034 短路规则）")
        order_obj = getattr(run, "purchase_order", None)
        write_label = (
            "4. ERP 写回（真实写入）"
            if (getattr(order_obj, "write_mode", None) == "erp")
            else "4. ERP 写回（本地打桩）"
        )
        step_names = {
            "load_inputs": "1. 补货输入加载",
            "compute_replenishment": "1. 补货数量决策",
            "select_supplier": "2. 采购计划（供应商选择）",
            "decide_policy": "3. 控制面策略判定",
            "create_draft": "3. 采购草稿 / PO",
            "create_approval": "3. 审批状态机",
            "write_erp": write_label,
            "track_arrival": "5. 到货跟踪",
        }
        st.dataframe(
            pd.DataFrame([{
                "环节": step_names.get(s.name, s.name),
                "状态": s.status,
                "说明": s.detail,
            } for s in run.steps]),
            hide_index=True, width="stretch",
        )

    st.markdown("#### 检查点与断点恢复（FR-035 / FR-036）")
    checkpoints = agent.checkpoints.list()
    if not checkpoints:
        st.caption("暂无检查点：先运行场景 1 或点击「一键跑通」。")
        return
    checkpoints.sort(key=lambda cp: str(cp.updated_at or ""), reverse=True)
    st.dataframe(
        pd.DataFrame([{
            "run_id": cp.run_id,
            "SKU": cp.run.sku,
            "检查点状态": cp.state,
            "运行状态": cp.run.status,
            "更新时间（北京时间）": _to_beijing_time(cp.updated_at),
        } for cp in checkpoints]),
        hide_index=True, width="stretch",
    )
    run_ids = [cp.run_id for cp in checkpoints]
    cc1, cc2 = st.columns([2, 1])
    with cc1:
        selected_run_id = st.selectbox(
            "选择检查点 run_id", options=run_ids, key="e2e-run-select",
            help="选择要查看或续跑的运行记录 ID（每次补货运行都会保存检查点，如 RUN-8BE60666B231）。「载入检查点」只回看该运行状态；「续跑」从该检查点继续（要求审批已完成，否则保持 PENDING_APPROVAL）；「刷新到货」按观察日读取 ERP 到货情况更新跟踪。",
        )
    with cc2:
        resume_role = st.selectbox(
            "恢复角色", options=["planner", "buyer", "viewer"], key="e2e-role",
            help="续跑时使用的 RBAC 身份：planner=可续跑并写入账本；buyer=无续跑权限会被拒绝；viewer=只读会被拒绝。审批由独立审批角色在「3. 采购执行」完成，此处不负责审批。",
        )
    b1, b2, b3 = st.columns(3)
    with b1:
        if st.button("载入检查点", key="e2e-load"):
            cp = agent.checkpoints.get(selected_run_id)
            if cp:
                st.session_state["repl_run"] = cp.run
                st.rerun()
    with b2:
        if st.button("续跑", key="e2e-resume"):
            try:
                st.session_state["repl_run"] = agent.resume(
                    selected_run_id, role=resume_role,
                    purchase_writer=resolve_purchase_writer(
                        services["settings"], services["client"],
                        session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY),
                    ),
                )
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}（审批未完成时保持 PENDING_APPROVAL）")
    with b3:
        if st.button("刷新到货", key="e2e-track"):
            try:
                st.session_state["repl_run"] = agent.refresh_tracking(
                    selected_run_id, check_date=date.today(), erp=services["adapter"], role="viewer"
                )
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")


def render_replenishment_page(services: dict[str, Any], spec: dict[str, Any]) -> None:
    st.header("智能供应链 Agent")
    _ws = write_side_state(services["settings"], session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY))
    st.caption(
        "补货决策 → 采购计划 → 采购执行 → 端到端闭环"
        + ("（写侧已开启：审批通过后真实写入 ERP 采购单）" if _ws["mode"] == "erp"
           else "（写回本地打桩，erp_written=False）")
    )
    # 停止/失败横幅只在页面顶部展示一次：占位符固定在页签之上，页签内动作更新状态后再回填
    banner_slot = st.empty()
    tab_decision, tab_plan, tab_exec, tab_closure, tab_aux = st.tabs([
        "1. 补货决策",
        "2. 采购计划",
        "3. 采购执行",
        "4. 闭环恢复",
        "辅助·预测/库存/审计",
    ])
    with tab_decision:
        _render_replenishment_tab(services, spec)
    with tab_plan:
        _render_procurement_plan_tab(services)
    with tab_exec:
        _render_purchase_execution_tab(services)
    with tab_closure:
        _render_closure_tab(services)
    with tab_aux:
        _render_forecast_tab(services)
        st.divider()
        _render_inventory_tab(services)
        st.divider()
        _render_audit_tab(services)
    with banner_slot.container():
        _render_stop_banner(st.session_state.get("repl_run"))

