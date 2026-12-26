"""工作台统一页面：工作台首页 / 审批中心 / 全局审计（Phase 4）。

- 工作台首页：3 个 Agent 卡片与快捷任务入口、待审批摘要、最近运行（来自跨 Agent 运行索引）；
- 审批中心：集中列出智能供应链采购单审批单，approver 角色批准/驳回，planner 触发 resume
  （权威校验 → 写 PO（写侧关闭时本地打桩 erp_written=False，开启时真实写入 ERP）→ 审批单 EXECUTED → 到货跟踪）；
- 全局审计：3 个 Agent 运行记录 + 智能供应链动作账本，按 Agent / 动作 / 风险 / 结果 /
  策略版本 / 时间过滤与聚合；导出中心提供 JSON 下载。

只读展示与本地状态索引；仅在写侧显式开启且经审批后，才向 ERP 写入采购单。
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from src.agents.run_index import (  # noqa: E402
    AGENT_FINANCE,
    AGENT_LABELS,
    AGENT_RESEARCH,
    AGENT_SUPPLY,
    needs_attention,
)
from src.interface.write_side import (  # noqa: E402
    WRITE_SIDE_SESSION_KEY,
    resolve_purchase_writer,
    write_side_state,
)

HOME_PAGE = "工作台首页"
APPROVAL_PAGE = "审批中心"
AUDIT_PAGE = "全局审计"
NAV_KEY = "nav-page"
PENDING_NAV_KEY = "nav-pending"

PAGE_SUPPLY = "智能供应链 Agent"
PAGE_RESEARCH = "选品分析 Agent"
PAGE_FINANCE = "财务对账 Agent"

_AGENT_CARDS: tuple[tuple[str, str, str, str], ...] = (
    (
        AGENT_SUPPLY,
        "按规格四场景组织：补货数量决策、采购计划（供应商选择）、采购执行（下单与审批）、端到端闭环与断点恢复。",
        "补货决策 · 采购计划 · 采购执行 · 闭环恢复",
        "home-goto-supply",
    ),
    (
        AGENT_RESEARCH,
        "输入品类关键词执行九步调研 Pipeline，输出带来源、证据、置信度与关键假设的结构化报告。",
        "九步调研 · 智能助手 · Markdown 报告",
        "home-goto-research",
    ),
    (
        AGENT_FINANCE,
        "核口径、拆利润、对差异：ERP 线上口径与课堂口径隔离，只读分析。",
        "利润桥 · 结算对账 · 回刷历史",
        "home-goto-finance",
    ),
)


def _goto(page: str) -> None:
    # 不能直接改导航 radio 的 session_state（控件实例化后禁止写入），
    # 改为记录待跳转页面，由 main() 在创建 radio 之前消费。
    st.session_state[PENDING_NAV_KEY] = page
    st.rerun()


def export_json_bytes(payload: Any) -> bytes:
    """导出统一为 UTF-8 JSON（Decimal / date 等通过 default=str 兜底）。"""
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def filter_run_records(
    records: Iterable[Mapping[str, Any]],
    *,
    agent_label: str | None = None,
    status_label: str | None = None,
    keyword: str | None = None,
    attention_only: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    kw = (keyword or "").strip().lower()
    for raw in records:
        record = dict(raw)
        if agent_label and record.get("agent_label") != agent_label:
            continue
        if status_label and record.get("status_label") != status_label:
            continue
        if attention_only and not needs_attention(record):
            continue
        if kw:
            haystack = " ".join(
                str(record.get(k) or "") for k in ("run_id", "agent_label", "kind", "title", "summary", "input_summary")
            ).lower()
            if kw not in haystack:
                continue
        if date_from is not None or date_to is not None:
            day = _record_date(record)
            if day is None:
                continue
            if date_from is not None and day < date_from:
                continue
            if date_to is not None and day > date_to:
                continue
        out.append(record)
    return out


def _record_date(record: Mapping[str, Any]) -> date | None:
    raw = record.get("updated_at") or record.get("created_at")
    if not raw:
        return None
    try:
        text = str(raw).replace("Z", "+00:00")
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def summarize_run_records(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [dict(r) for r in records]
    by_agent: Counter[str] = Counter(str(r.get("agent_label") or "—") for r in rows)
    by_status: Counter[str] = Counter(str(r.get("status_label") or r.get("status") or "—") for r in rows)
    attention = sum(1 for r in rows if needs_attention(r))
    return {
        "total": len(rows),
        "attention": attention,
        "by_agent": dict(sorted(by_agent.items())),
        "by_status": dict(sorted(by_status.items())),
    }


def _approval_checkpoints(services: dict[str, Any]) -> list[Any]:
    items = [
        cp for cp in services["agent"].checkpoints.list()
        if cp.run.approval is not None
    ]
    items.sort(key=lambda cp: str(cp.updated_at or ""), reverse=True)
    return items


def render_home_page(services: dict[str, Any]) -> None:
    store = services["state_store"]
    records = store.list_run_records()
    summary = summarize_run_records(records)
    pending = [cp for cp in _approval_checkpoints(services) if cp.state == "PENDING_APPROVAL"]
    last_updated = str(records[0].get("updated_at") or "—")[:19].replace("T", " ") if records else "—"

    st.header("工作台首页")
    _ws = write_side_state(services["settings"], session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY))
    st.caption(
        "3 Agent 首期（智能供应链 / 选品分析 / 财务对账）· 关键决策人工把关 · ERP 只读契约已接入 · "
        + ("写侧已开启（采购单真实写入 ERP）" if _ws["mode"] == "erp" else "写侧未启用（采购单写回为本地打桩）")
    )
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("运行记录", summary["total"])
    m2.metric("待审批", len(pending))
    m3.metric("需关注", summary["attention"])
    m4.metric("最近运行(UTC)", last_updated)

    st.markdown("#### Agent 工作区")
    cols = st.columns(3)
    for col, (agent_key, description, tagline, button_key) in zip(cols, _AGENT_CARDS):
        agent_records = [r for r in records if r.get("agent_key") == agent_key]
        agent_attention = sum(1 for r in agent_records if needs_attention(r))
        with col:
            st.subheader(AGENT_LABELS[agent_key])
            st.caption(tagline)
            st.write(description)
            c1, c2 = st.columns(2)
            c1.metric("运行记录", len(agent_records))
            c2.metric("需关注", agent_attention)
            if agent_records:
                latest = agent_records[0]
                st.caption(
                    f"最近：{latest.get('kind')} · {latest.get('title')} · "
                    f"{latest.get('status_label') or latest.get('status')}"
                )
            else:
                st.caption("暂无运行记录")
            if st.button(f"进入 {AGENT_LABELS[agent_key]}", key=button_key):
                _goto(AGENT_LABELS[agent_key])

    st.markdown("#### 快速入口")
    q1, q2, q3, q4 = st.columns(4)
    with q1:
        if st.button("发起自动补货", key="home-quick-supply"):
            _goto(PAGE_SUPPLY)
    with q2:
        if st.button("发起选品调研", key="home-quick-research"):
            _goto(PAGE_RESEARCH)
    with q3:
        if st.button("发起财务分析", key="home-quick-finance"):
            _goto(PAGE_FINANCE)
    with q4:
        if st.button("打开审批中心", key="home-quick-approval"):
            _goto(APPROVAL_PAGE)

    st.markdown("#### 待审批队列（预览）")
    if pending:
        st.dataframe(
            pd.DataFrame([
                {
                    "run_id": cp.run_id,
                    "SKU": cp.run.sku,
                    "建议数量": (cp.run.decision_metrics or {}).get("suggested_qty"),
                    "货值(CNY)": (cp.run.decision_metrics or {}).get("cargo_value"),
                    "审批单": cp.run.approval.request_id if cp.run.approval else "—",
                    "状态": "待审批",
                    "更新时间(UTC)": str(cp.updated_at or "")[:19].replace("T", " "),
                }
                for cp in pending
            ]),
            hide_index=True, width="stretch",
        )
        st.caption("审批需 approver 角色；批准后由 planner 触发 resume（权威校验 + 写 PO + 到货跟踪）。")
    else:
        st.caption("暂无待审批采购单：在「智能供应链 Agent → 1. 补货决策」运行后生成。")

    st.markdown("#### 最近运行（跨 Agent 运行索引）")
    if records:
        st.dataframe(
            pd.DataFrame([
                {
                    "更新时间(UTC)": str(r.get("updated_at") or "")[:19].replace("T", " "),
                    "Agent": r.get("agent_label"),
                    "类型": r.get("kind"),
                    "对象": r.get("title"),
                    "状态": r.get("status_label") or r.get("status"),
                    "摘要": r.get("summary"),
                }
                for r in records[:10]
            ]),
            hide_index=True, width="stretch",
        )
        st.download_button(
            "下载全部运行索引 JSON", data=export_json_bytes(records),
            file_name="agent_run_index.json", mime="application/json", key="home-download-runs",
        )
    else:
        st.caption("暂无运行记录：从上方任一 Agent 入口发起一次任务后，这里会出现统一索引（落盘 data/state/runs/）。")


def render_approval_page(services: dict[str, Any]) -> None:
    agent = services["agent"]
    _ws = write_side_state(services["settings"], session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY))
    st.header("审批中心")
    st.caption(
        "集中处理智能供应链采购单审批（本地状态检查点）：仅 approver 角色可批准/驳回，审批人须在审批链内；"
        + (
            "resume 由 planner 触发（权威校验 → 写 PO 真实写入 ERP → 审批单 EXECUTED → 到货跟踪）；"
            if _ws["mode"] == "erp" else
            "resume 由 planner 触发（权威校验 → 写 PO 本地打桩 erp_written=False → 审批单 EXECUTED → 到货跟踪）；"
        )
        + "每次批准/驳回/执行入动作账本。"
    )
    items = _approval_checkpoints(services)
    counts = Counter(cp.run.status for cp in items)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("待审批", counts.get("PENDING_APPROVAL", 0))
    c2.metric("已批准待执行", counts.get("APPROVED", 0))
    c3.metric(
        "已执行",
        counts.get("EXECUTED_LOCAL", 0) + counts.get("EXECUTED", 0),
    )
    c4.metric("驳回 / 失败", counts.get("REJECTED", 0) + counts.get("FAILED", 0))

    if not items:
        st.info("暂无审批单：请先在「智能供应链 Agent → 1. 补货数量决策」运行一次生成采购草稿与审批单。")
        if st.button("前往智能供应链 Agent", key="approval-center-goto-supply"):
            _goto(PAGE_SUPPLY)
        return

    st.markdown("#### 审批单列表")
    st.dataframe(
        pd.DataFrame([
            {
                "run_id": cp.run_id,
                "SKU": cp.run.sku,
                "建议数量": (cp.run.decision_metrics or {}).get("suggested_qty"),
                "货值(CNY)": (cp.run.decision_metrics or {}).get("cargo_value"),
                "审批单": cp.run.approval.request_id if cp.run.approval else "—",
                "审批状态": cp.run.approval.state.value if cp.run.approval else "—",
                "已批准": "、".join(cp.run.approval.approved_by) if cp.run.approval else "—",
                "所需审批人": "、".join(cp.run.approval.required_approvers) if cp.run.approval else "—",
                "运行状态": cp.run.status,
                "更新时间(UTC)": str(cp.updated_at or "")[:19].replace("T", " "),
            }
            for cp in items
        ]),
        hide_index=True, width="stretch",
    )

    last = st.session_state.get("approval_center_last")
    if last:
        st.success(last)

    run_ids = [cp.run_id for cp in items]
    default_index = next((i for i, cp in enumerate(items) if cp.state == "PENDING_APPROVAL"), 0)
    selected_id = st.selectbox("选择审批单", options=run_ids, index=default_index, key="approval-center-run")
    cp = next((x for x in items if x.run_id == selected_id), None)
    if cp is None:
        return
    run = cp.run
    approval = run.approval
    order = getattr(run, "purchase_order", None)
    st.markdown(f"#### 审批单详情：`{run.run_id}`")
    st.json(
        {
            "run_id": run.run_id,
            "SKU": run.sku,
            "状态": run.status,
            "审批单": approval.request_id if approval else None,
            "审批状态": approval.state.value if approval else None,
            "审批链": list(approval.required_approvers) if approval else None,
            "已批准": list(approval.approved_by) if approval else None,
            "驳回原因": approval.reject_reason if approval else None,
            "执行引用": approval.execution_ref if approval else None,
            "采购单 PO 号": order.po_no if order else None,
            "采购单状态": order.status if order else None,
            "写回回执": order.write_receipt if order else None,
            "到货跟踪": run.tracking,
        },
        expanded=False,
    )

    if run.status == "PENDING_APPROVAL" and approval is not None:
        st.markdown("##### 人工审批")
        role = st.selectbox(
            "审批角色（RBAC：仅 approver 可批准/驳回；其他角色会被 PermissionDenied 拒绝）",
            options=["approver", "planner", "buyer", "viewer"], key="approval-center-role",
        )
        default_approver = approval.required_approvers[0] if approval.required_approvers else "采购经理"
        a1, a2 = st.columns(2)
        with a1:
            approver = st.text_input("审批人（须在审批链内）", value=default_approver, key="approval-center-approver")
            if st.button("批准", key="approval-center-approve"):
                try:
                    result = agent.approve(run.run_id, approver=approver, role=role)
                    st.session_state["approval_center_last"] = (
                        f"{approver} 已批准 {run.run_id}；审批单 {result.approval.state.value if result.approval else '—'}，"
                        f"运行状态 {result.status}"
                    )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001 - 界面展示可读错误
                    st.error(f"{type(exc).__name__}: {exc}")
        with a2:
            reason = st.text_input("驳回原因", value="", key="approval-center-reason")
            if st.button("驳回", key="approval-center-reject"):
                try:
                    result = agent.reject(run.run_id, actor=approver, reason=reason, role=role)
                    st.session_state["approval_center_last"] = (
                        f"{approver} 已驳回 {run.run_id}；原因：{reason or '未填写'}；运行状态 {result.status}"
                    )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")
    elif run.status == "APPROVED":
        st.markdown("##### 审批已通过，等待执行")
        st.caption(
            "resume 由 planner 触发：权威校验（供应商须在 ERP 主数据、数量 > 0，fail-closed）→ 写 PO"
            + ("（真实写入 ERP）" if _ws["mode"] == "erp" else "（本地打桩）")
            + " → 审批单 EXECUTED → 到货跟踪。"
        )
        if st.button("执行 resume（权威校验 + 写 PO + 审批单 EXECUTED + 到货跟踪）", key="approval-center-resume"):
            try:
                result = agent.resume(
                    run.run_id, role="planner",
                    purchase_writer=resolve_purchase_writer(
                        services["settings"], services["client"],
                        session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY),
                    ),
                )
                po_no = result.purchase_order.po_no if result.purchase_order else None
                st.session_state["approval_center_last"] = (
                    f"已执行 {run.run_id}：状态 {result.status}，PO {po_no or '—'}"
                    f"（{'已写入 ERP' if result.status == 'EXECUTED' else '本地打桩 erp_written=False'}），"
                    f"审批单 {result.approval.state.value if result.approval else '—'}"
                )
                st.session_state["repl_run"] = result
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")
    elif run.status in ("EXECUTED_LOCAL", "EXECUTED"):
        st.markdown(
            "##### 已执行（已写入 ERP），可刷新到货状态"
            if run.status == "EXECUTED" else "##### 已执行（本地打桩），可刷新到货状态"
        )
        st.caption(
            f"PO {order.po_no if order else '—'}；写回模式 {order.write_mode if order else '—'}；"
            f"erp_written={bool((order.write_receipt or {}).get('erp_written')) if order else False}"
        )
        tc1, tc2 = st.columns([2, 1])
        with tc1:
            check_day = st.date_input("检查日期（>= ETA 视为已到；不填按观察日）", value=date.today(), key="approval-center-check-date")
        with tc2:
            st.markdown("&nbsp;")
            if st.button("刷新到货状态（只读 /purchase-orders）", key="approval-center-refresh"):
                try:
                    result = agent.refresh_tracking(
                        run.run_id, check_date=check_day, erp=services["adapter"], role="viewer"
                    )
                    tracking = result.tracking or {}
                    st.session_state["approval_center_last"] = (
                        f"已刷新 {run.run_id} 到货状态：{tracking.get('state')}（ETA {tracking.get('eta')}）"
                    )
                    st.session_state["repl_run"] = result
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")
    else:
        st.caption(f"当前状态 {run.status}，无待处理审批动作。")

    if st.button("在「智能供应链 Agent」页查看该运行", key="approval-center-open-run"):
        st.session_state["repl_run"] = run
        _goto(PAGE_SUPPLY)


def _iso_utc_range(picked: Any) -> tuple[datetime | None, datetime | None]:
    if isinstance(picked, (tuple, list)) and len(picked) == 2:
        d0, d1 = picked
        return (
            datetime.combine(d0, time.min, tzinfo=timezone.utc),
            datetime.combine(d1, time.max, tzinfo=timezone.utc),
        )
    return None, None


def _ledger_dict(record: Any) -> dict[str, Any]:
    if hasattr(record, "to_dict"):
        return dict(record.to_dict())
    return dict(record)


def render_audit_page(services: dict[str, Any]) -> None:
    store = services["state_store"]
    ledger = services["ledger"]
    all_records = store.list_run_records()
    all_ledger = [_ledger_dict(r) for r in ledger.all_records()]
    finance_runs = store.list_finance_runs()

    st.header("全局审计")
    st.caption(
        "统一查看 3 个 Agent 的运行记录与智能供应链动作账本；只读展示与本地导出，不修改任何记录。"
        "运行索引落盘 data/state/runs/，账本落盘 data/state/ledger.jsonl。"
    )
    tab_runs, tab_ledger, tab_export = st.tabs(["运行记录", "动作账本", "导出中心"])

    with tab_runs:
        st.markdown("#### 跨 Agent 运行记录")
        agent_options = ["全部", AGENT_LABELS[AGENT_SUPPLY], AGENT_LABELS[AGENT_RESEARCH], AGENT_LABELS[AGENT_FINANCE]]
        statuses = sorted({str(r.get("status_label") or r.get("status") or "—") for r in all_records})
        f1, f2, f3 = st.columns(3)
        f_agent = f1.selectbox("Agent", options=agent_options, key="global-agent")
        f_status = f2.selectbox("状态", options=["全部", *statuses], key="global-status")
        f_kw = f3.text_input("关键字（运行 ID / 类型 / 对象 / 摘要）", key="global-kw")
        g1, g2 = st.columns([1, 2])
        attention_only = g1.checkbox("仅看需关注（停止/失败/驳回/终止）", key="global-attention")
        use_time = g2.checkbox("按更新时间过滤（UTC 日期）", key="global-run-time")
        date_from = date_to = None
        if use_time:
            picked = st.date_input(
                "更新时间范围（UTC，起止日期）",
                value=(date.today() - timedelta(days=7), date.today()),
                key="global-run-range",
            )
            if isinstance(picked, (tuple, list)) and len(picked) == 2:
                date_from, date_to = picked
        filtered = filter_run_records(
            all_records,
            agent_label=None if f_agent == "全部" else f_agent,
            status_label=None if f_status == "全部" else f_status,
            keyword=f_kw,
            attention_only=attention_only,
            date_from=date_from,
            date_to=date_to,
        )
        summary = summarize_run_records(filtered)
        m1, m2, m3 = st.columns(3)
        m1.metric("命中 / 全部记录", f"{len(filtered)}/{len(all_records)}")
        m2.metric("需关注", summary["attention"])
        m3.metric("涉及 Agent 数", len(summary["by_agent"]))
        if filtered:
            a1, a2 = st.columns(2)
            with a1:
                st.markdown("**按 Agent 计数**")
                st.dataframe(pd.DataFrame([{"Agent": k, "计数": v} for k, v in summary["by_agent"].items()]), hide_index=True, width="stretch")
            with a2:
                st.markdown("**按状态计数**")
                st.dataframe(pd.DataFrame([{"状态": k, "计数": v} for k, v in summary["by_status"].items()]), hide_index=True, width="stretch")
            st.dataframe(
                pd.DataFrame([
                    {
                        "运行 ID": r.get("run_id"),
                        "更新时间(UTC)": str(r.get("updated_at") or "")[:19].replace("T", " "),
                        "Agent": r.get("agent_label"),
                        "类型": r.get("kind"),
                        "对象": r.get("title"),
                        "状态": r.get("status_label") or r.get("status"),
                        "摘要": r.get("summary"),
                        "输入摘要": r.get("input_summary"),
                    }
                    for r in filtered
                ]),
                hide_index=True, width="stretch",
            )
            st.download_button(
                "下载筛选结果 JSON", data=export_json_bytes(filtered),
                file_name="agent_runs_filtered.json", mime="application/json", key="global-dl-runs",
            )
        else:
            st.caption("当前条件下无运行记录。" if all_records else "暂无运行记录：先运行任一 Agent。")

    with tab_ledger:
        st.markdown("#### 智能供应链动作账本")
        if not all_ledger:
            st.caption("动作账本暂无记录：在「智能供应链 Agent → 1. 补货决策」运行一次后生成。")
        else:
            actions = sorted({str(r.get("action_type") or "") for r in all_ledger})
            risks = sorted({str(r.get("risk_level") or "") for r in all_ledger})
            results = sorted({str(r.get("result") or "") for r in all_ledger})
            versions = sorted({str(r.get("policy_version") or "") for r in all_ledger})
            l1, l2, l3 = st.columns(3)
            f_action = l1.selectbox("动作类型", ["全部", *actions], key="global-ledger-action")
            f_risk = l2.selectbox("风险等级", ["全部", *risks], key="global-ledger-risk")
            f_result = l3.selectbox("结果", ["全部", *results], key="global-ledger-result")
            l4, l5, l6 = st.columns(3)
            f_target = l4.text_input("对象（精确匹配，留空=全部）", key="global-ledger-target")
            f_version = l5.selectbox("策略版本", ["全部", *versions], key="global-ledger-version")
            use_ledger_time = l6.checkbox("按时间过滤（UTC 日期）", key="global-ledger-time")
            lfrom = lto = None
            if use_ledger_time:
                picked = st.date_input(
                    "账本时间范围（UTC，起止日期）",
                    value=(date.today() - timedelta(days=7), date.today()),
                    key="global-ledger-range",
                )
                lfrom, lto = _iso_utc_range(picked)
            kwargs: dict[str, Any] = {
                "action_type": None if f_action == "全部" else f_action,
                "risk_level": None if f_risk == "全部" else f_risk,
                "result": None if f_result == "全部" else f_result,
                "policy_version": None if f_version == "全部" else f_version,
                "target": f_target.strip() or None,
                "created_from": lfrom,
                "created_to": lto,
            }
            filtered_ledger = ledger.list_records(**kwargs)
            agg = ledger.aggregate(**kwargs)
            lm1, lm2, lm3 = st.columns(3)
            lm1.metric("命中 / 全部记录", f"{len(filtered_ledger)}/{len(all_ledger)}")
            lm2.metric("结果分类数", len(agg["by_result"]))
            lm3.metric("风险分类数", len(agg["by_risk"]))
            t1, t2 = st.columns(2)
            with t1:
                st.markdown("**按结果计数**")
                st.dataframe(pd.DataFrame([{"结果": k, "计数": v} for k, v in sorted(agg["by_result"].items())]), hide_index=True, width="stretch")
            with t2:
                st.markdown("**按风险等级计数**")
                st.dataframe(pd.DataFrame([{"风险等级": k, "计数": v} for k, v in sorted(agg["by_risk"].items())]), hide_index=True, width="stretch")
            if filtered_ledger:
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
                        for r in filtered_ledger
                    ]),
                    hide_index=True, width="stretch",
                )
                st.download_button(
                    "下载筛选账本 JSON", data=export_json_bytes([_ledger_dict(r) for r in filtered_ledger]),
                    file_name="action_ledger_filtered.json", mime="application/json", key="global-dl-ledger",
                )
            else:
                st.caption("当前过滤条件下无账本记录。")

    with tab_export:
        st.markdown("#### 导出中心（统一 JSON 下载）")
        st.caption(
            "数据来自本机 data/state：运行索引（data/state/runs/）、财务运行记录（finance_runs/）、动作账本（ledger.jsonl）。"
            "选品报告 Markdown 在「选品分析 Agent」页签单次下载；财务页面支持按 run 下载；导出不改动任何状态。"
        )
        supply_records = [r for r in all_records if r.get("agent_key") == AGENT_SUPPLY]
        e1, e2 = st.columns(2)
        with e1:
            st.markdown("**运行索引**")
            st.download_button(
                "下载全部运行索引 JSON", data=export_json_bytes(all_records),
                file_name="agent_run_index.json", mime="application/json", key="global-export-runs",
            )
            st.caption(f"共 {len(all_records)} 条（3 Agent 运行摘要）")
        with e2:
            st.markdown("**补货运行摘要**")
            st.download_button(
                "下载补货运行摘要 JSON", data=export_json_bytes(supply_records),
                file_name="supply_chain_runs.json", mime="application/json", key="global-export-supply",
            )
            st.caption(f"共 {len(supply_records)} 条（含待审批 / 已执行 / 失败）")
        e3, e4 = st.columns(2)
        with e3:
            st.markdown("**财务运行记录**")
            st.download_button(
                "下载财务运行记录 JSON", data=export_json_bytes(finance_runs),
                file_name="finance_runs.json", mime="application/json", key="global-export-finance",
            )
            st.caption(f"共 {len(finance_runs)} 条（口径版本化回刷历史，永不覆盖）")
        with e4:
            st.markdown("**动作账本**")
            st.download_button(
                "下载动作账本 JSON", data=export_json_bytes(all_ledger),
                file_name="action_ledger.json", mime="application/json", key="global-export-ledger",
            )
            st.caption(f"共 {len(all_ledger)} 条（盖章 policy_version）")


__all__ = [
    "HOME_PAGE",
    "APPROVAL_PAGE",
    "AUDIT_PAGE",
    "NAV_KEY",
    "PENDING_NAV_KEY",
    "PAGE_SUPPLY",
    "PAGE_RESEARCH",
    "PAGE_FINANCE",
    "export_json_bytes",
    "filter_run_records",
    "summarize_run_records",
    "render_home_page",
    "render_approval_page",
    "render_audit_page",
]
