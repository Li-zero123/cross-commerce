"""Streamlit 工作台。

启动：streamlit run src/interface/streamlit_app.py
- 自动补货 Agent（Phase 3）：真实计算、停止条件、供应商评分、审批与检查点、账本；
- 其余 6 个 Agent 页面为骨架（计算在后续批次实现）；
- 系统页可执行真实只读自检：health / 认证 / me / 25 个只读 GET 接口探测；
- 写侧不启用：不存在任何采购写接口调用。
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from src.adapters.erp_adapter import ERPAdapter  # noqa: E402
from src.adapters.erp_client import ERPClient  # noqa: E402
from src.adapters.erp_contracts import CONTRACTS, get_contract  # noqa: E402
from src.agents.replenishment import ReplenishmentAgent  # noqa: E402
from src.agents.replenishment_inputs import (  # noqa: E402
    DEMO_AS_OF,
    DEMO_BUDGET,
    DEMO_SKU,
    build_demo_inputs,
    build_erp_inputs,
    build_golden_inputs,
)
from src.config import GOLDEN_DIR, load_settings  # noqa: E402
from src.control.approvals import ApprovalMachine  # noqa: E402
from src.control.ledger import ActionLedger  # noqa: E402
from src.domain.errors import ERPAuthError, ERPTransportError  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402
from src.repositories.memory import GoldenJsonStore, MemoryDraftRepository  # noqa: E402
from src.repositories.snapshot import SnapshotStore, TTLCache  # noqa: E402
from src.rules.golden import run_golden_selfcheck  # noqa: E402

SYSTEM_PAGE = "系统状态与接口探测"
RULES_PAGE = "规则引擎金样自检"

AGENT_SPECS: dict[str, dict[str, Any]] = {
    "自动补货 Agent": {
        "goal": "降低库存资金占用、减少缺货：做到何时补、补多少、找谁买可复算、可审计、可人工把关。",
        "note": "Phase 3 已实现：补货公式、8 类停止条件、在途抵扣、供应商评分、采购草稿与审批状态机、检查点恢复与动作账本（写侧不启用）。",
        "contracts": [
            "replenishment", "products", "supplier_quotes", "suppliers", "inventory",
            "stock_balances", "stock_transfers", "shipments", "sales_orders",
            "purchase_orders", "approvals",
        ],
        "fields": [
            {"label": "SKU", "name": "sku", "type": "text", "placeholder": "如 DRS-RD-S"},
            {"label": "观察日 (as_of)", "name": "as_of", "type": "date", "default": date(2026, 11, 29)},
            {"label": "幂等键", "name": "idempotency_key", "type": "text", "help": "同键换数量将停止并报 idempotency_conflict"},
            {"label": "角色", "name": "role", "type": "select", "options": ["planner", "buyer", "viewer"]},
        ],
    },
    "库存优化 Agent": {
        "goal": "减少滞销库存、提高周转率，识别账龄未知批次并给出调拨/清库建议（只建议，不执行）。",
        "note": "Phase 1 仅骨架。库存结构拆解、账龄滞销分层、周转与可售天数、缺数据标注「未知」在 Phase 3 实现。",
        "contracts": ["inventory", "stock_balances", "stock_transfers", "shipments", "inventory_aging", "products", "sales_orders"],
        "fields": [
            {"label": "SKU", "name": "sku", "type": "text", "placeholder": "如 MY-DEMO-R001-BL-S"},
            {"label": "观察日 (as_of)", "name": "as_of", "type": "date", "default": date(2026, 11, 29)},
            {"label": "账龄分桶", "name": "bucket", "type": "select", "options": ["全部", "0–30", "31–60", "61–90", "91–180", "181–365", ">365", "待核对"]},
        ],
    },
    "选品分析 Agent": {
        "goal": "输入品类关键词，完成 9 步调研 Pipeline 并输出带来源、证据、置信度、更新时间的结构化报告。",
        "note": "Phase 1 仅骨架。9 步 Pipeline、五维评分、利润率终止规则、缓存 6 小时与降级策略在 Phase 3 实现。",
        "contracts": ["products", "sales_orders", "sales_report", "dashboard", "supplier_quotes", "suppliers"],
        "fields": [
            {"label": "品类关键词", "name": "keyword", "type": "text", "placeholder": "如 women casual clothing"},
            {"label": "目标站点", "name": "site", "type": "select", "options": ["US", "UK", "DE", "JP", "CA"]},
            {"label": "报告语言", "name": "language", "type": "select", "options": ["中文", "English"]},
        ],
    },
    "广告经营 Agent": {
        "goal": "按一致归因窗口与粒度分析广告漏斗，形成可审批的单变量实验建议单（不自动调参）。",
        "note": "Phase 1 仅骨架。漏斗加权聚合（先加金额再相除）、下钻诊断、库存广告联合决策卡与实验单在 Phase 3 实现。",
        "contracts": ["ad_traffic", "ad_report", "sales_report", "dashboard"],
        "fields": [
            {"label": "分析维度", "name": "dimension", "type": "select", "options": ["keywords", "search-terms", "placement"]},
            {"label": "开始日期", "name": "date_from", "type": "date", "default": date(2026, 11, 1)},
            {"label": "结束日期", "name": "date_to", "type": "date", "default": date(2026, 11, 30)},
            {"label": "归因窗口", "name": "window", "type": "select", "options": ["7 天（实测唯一可用口径）"]},
        ],
    },
    "财务对账 Agent": {
        "goal": "先核口径、再拆要素、最后解释差异；回答销售增长利润为何下降、平台应结算与实际结算为何对不上。",
        "note": "Phase 1 仅骨架。四类口径、利润桥、汇率校验（缺汇率即停）、对账匹配键与差异表、敏感性分析在 Phase 3 实现。",
        "contracts": ["exchange_rates", "exchange_rates_history", "commercial_invoices", "accounts_receivable", "accounts_payable", "sales_orders", "shipments", "purchase_orders"],
        "fields": [
            {"label": "订单号", "name": "order_sn", "type": "text", "placeholder": "如 CS-DEMO-20261119-001"},
            {"label": "币种", "name": "currency", "type": "select", "options": ["USD", "CNY"]},
            {"label": "观察日 (as_of)", "name": "as_of", "type": "date", "default": date(2026, 11, 29)},
        ],
    },
    "智能售后 Agent": {
        "goal": "退货根因分析、带来源客服草稿与安全/合规升级；第一阶段人工辅助交互，审核后复制回消息中心。",
        "note": "Phase 1 仅骨架。RMA 流程、售后四数字、退货率低样本保护、引用核验与提示注入防护在 Phase 3 实现。",
        "contracts": ["sales_returns", "sales_orders", "audit_logs"],
        "fields": [
            {"label": "买家问题（从 Seller Central 复制）", "name": "buyer_message", "type": "textarea"},
            {"label": "订单号", "name": "order_sn", "type": "text"},
            {"label": "退货单状态", "name": "state", "type": "select", "options": ["全部", "draft", "authorized", "received", "refunded", "cancelled"]},
        ],
    },
    "销量预测 Agent": {
        "goal": "为采购、库存、营销提供预测能力：确定性基线（7d/30d 移动平均 + 区间假设），不训练机器学习模型。",
        "note": "Phase 1 仅骨架。确定性基线、异常剔除、区间与置信度、与补货/库存口径联动在 Phase 3 实现。",
        "contracts": ["sales_orders", "replenishment", "sales_report", "dashboard"],
        "fields": [
            {"label": "SKU", "name": "sku", "type": "text", "placeholder": "如 DRS-RD-S"},
            {"label": "基线口径", "name": "baseline", "type": "select", "options": ["7d/30d 移动平均（确定性基线）"]},
            {"label": "观察日 (as_of)", "name": "as_of", "type": "date", "default": date(2026, 11, 29)},
        ],
    },
}


@st.cache_resource(show_spinner=False)
def get_services() -> dict[str, Any]:
    configure_logging()
    settings = load_settings()
    erp_cache = TTLCache(ttl_seconds=settings.erp_cache_ttl_seconds)
    client = ERPClient(
        base_url=settings.erp_base_url,
        app_id=settings.erp_app_id,
        app_secret=settings.erp_app_secret,
        verify_ssl=settings.erp_verify_ssl,
        timeout_seconds=settings.erp_timeout_seconds,
        max_retries=settings.erp_max_retries,
        backoff_seconds=settings.erp_backoff_seconds,
        token_ttl_margin_seconds=settings.erp_token_ttl_margin_seconds,
    )
    adapter = ERPAdapter(client, cache=erp_cache)
    ledger = ActionLedger()
    drafts = MemoryDraftRepository()
    agent = ReplenishmentAgent(
        ledger=ledger,
        approvals=ApprovalMachine(),
        drafts=drafts,
        write_side_enabled=settings.write_side_enabled,
    )
    return {
        "settings": settings,
        "client": client,
        "adapter": adapter,
        "erp_cache": erp_cache,
        "selection_cache": TTLCache(ttl_seconds=settings.selection_cache_ttl_seconds),
        "snapshots": SnapshotStore(),
        "ledger": ledger,
        "drafts": drafts,
        "agent": agent,
        "golden_store": GoldenJsonStore(GOLDEN_DIR),
    }


def _friendly_error(exc: Exception, settings: Any) -> tuple[str, str | None]:
    raw = scrub(f"{type(exc).__name__}: {exc}", secrets=(settings.erp_app_secret, settings.llm_api_key))
    hint = None
    if isinstance(exc, ERPAuthError):
        hint = "请检查 ERP_APP_ID / ERP_APP_SECRET 是否正确（凭据只从环境变量读取）。"
    elif isinstance(exc, ERPTransportError):
        hint = "请检查网络连通性；测试环境模拟 ERP 为自签名证书，需 ERP_VERIFY_SSL=false。"
    return raw, hint


def _render_field(field: dict[str, Any], key_prefix: str) -> None:
    label = field["label"]
    ftype = field.get("type", "text")
    widget_key = f"{key_prefix}-{field.get('name', label)}"
    help_text = field.get("help")
    if ftype == "text":
        st.text_input(label, key=widget_key, placeholder=field.get("placeholder", ""), help=help_text)
    elif ftype == "textarea":
        st.text_area(label, key=widget_key, height=140, placeholder=field.get("placeholder", ""), help=help_text)
    elif ftype == "date":
        st.date_input(label, key=widget_key, value=field.get("default", date.today()), help=help_text)
    elif ftype == "number":
        st.number_input(label, key=widget_key, value=field.get("default", 0), step=field.get("step", 1), help=help_text)
    elif ftype == "select":
        st.selectbox(label, options=field["options"], key=widget_key, help=help_text)
    else:  # pragma: no cover - 配置错误直接暴露
        raise ValueError(f"未知字段类型: {ftype}")


def render_agent_page(name: str, spec: dict[str, Any]) -> None:
    st.header(name)
    st.write(spec["goal"])
    st.info(spec["note"])
    with st.form(key=f"form-{name}", clear_on_submit=False):
        for field in spec["fields"]:
            _render_field(field, key_prefix=f"{name}-field")
        st.form_submit_button("开始分析（Phase 3 启用）", disabled=True)
    with st.expander("依赖的 ERP 接口契约（只读）", expanded=False):
        for key in spec["contracts"]:
            contract = get_contract(key)
            note = f"；{'；'.join(contract.notes)}" if contract.notes else ""
            st.markdown(f"- `{contract.method} {contract.path}`（{contract.name}）{note}")


def render_system_page(services: dict[str, Any]) -> None:
    settings = services["settings"]
    client: ERPClient = services["client"]
    adapter: ERPAdapter = services["adapter"]

    st.header("系统状态与接口探测")
    st.caption("只读访问 ERP；写侧已确认不启用，代码中不存在采购写接口。凭据仅来自环境变量，界面不回显。")

    col1, col2, col3 = st.columns(3)
    col1.metric("已登记契约", len(CONTRACTS))
    col2.metric("只读 GET 接口", len([c for c in CONTRACTS if c.method == "GET"]))
    col3.metric("写侧状态", "未启用")

    if not settings.erp_credentials_ready():
        st.warning("未检测到 ERP_APP_ID / ERP_APP_SECRET。请复制 .env.example 为 .env 并填写（.env 不提交 Git）。")

    left, right = st.columns([1, 1])
    with left:
        if st.button("ERP 连接自检（health / 认证 / me）"):
            result: dict[str, Any] = {"health": None, "token_ok": False, "me": None, "error": None, "hint": None}
            try:
                result["health"] = client.health()
                client.authenticate()
                result["token_ok"] = True
                result["me"] = client.me()
            except Exception as exc:  # noqa: BLE001 - 展示可读错误
                result["error"], result["hint"] = _friendly_error(exc, settings)
            st.session_state["conn_result"] = result
    with right:
        if st.button("探测全部只读 GET 接口（25 个，真实调用 ERP）"):
            with st.spinner("正在按契约最小参数探测 25 个只读接口..."):
                st.session_state["probe_results"] = adapter.probe_all()

    conn = st.session_state.get("conn_result")
    if conn:
        if conn.get("error"):
            st.error(conn["error"])
            if conn.get("hint"):
                st.caption(conn["hint"])
        else:
            health = conn.get("health") or {}
            st.success(
                "连接正常："
                f"service={health.get('service')}，version={health.get('version')}，"
                f"schema_version={health.get('schema_version')}，status={health.get('status')}"
            )
            st.json({"health": health, "token_ok": conn.get("token_ok"), "me": conn.get("me")}, expanded=False)

    probe_results = st.session_state.get("probe_results")
    if probe_results:
        passed = sum(1 for r in probe_results if r["ok"])
        total = len(probe_results)
        if passed == total:
            st.success(f"只读探测完成：{passed}/{total} 通过。")
        else:
            st.warning(f"只读探测完成：{passed}/{total} 通过，{total - passed} 个失败。")
        rows = [
            {
                "序号": r["index"],
                "接口": r["name"],
                "契约键": r["key"],
                "方法": r["method"],
                "路径": r["path"],
                "探测参数": str(r["params"]),
                "结果": "通过" if r["ok"] else "失败",
                "状态": r["status"],
                "total": r["total"],
                "items": r["items"],
                "耗时(ms)": r["elapsed_ms"],
                "错误": r["error"],
            }
            for r in probe_results
        ]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    with st.expander("运行时配置（已脱敏）", expanded=False):
        rows = [{"配置项": k, "值": str(v)} for k, v in settings.public_summary().items()]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        if settings.write_side_enabled:
            st.warning("环境变量 ERP_WRITE_SIDE_ENABLED=true，但本期代码不含任何写接口，仍不会产生 ERP 写操作。")

    with st.expander("26 接口契约台账（只读）", expanded=False):
        ledger = [
            {
                "序号": c.index,
                "契约键": c.key,
                "名称": c.name,
                "分类": c.category,
                "方法": c.method,
                "路径": c.path,
                "认证": c.auth,
                "分页": "是" if c.paginated else "否",
                "允许参数数": len(c.params),
                "白名单来源": "实测" if c.whitelist_source == "measured" else "Excel 文档",
                "说明": c.description,
            }
            for c in CONTRACTS
        ]
        st.dataframe(pd.DataFrame(ledger), hide_index=True, width="stretch")
        selector = st.selectbox(
            "查看单个接口参数白名单",
            options=[f"#{c.index} {c.key} · {c.name}" for c in CONTRACTS],
        )
        selected_index = [f"#{c.index} {c.key} · {c.name}" for c in CONTRACTS].index(selector)
        contract = CONTRACTS[selected_index]
        st.markdown(f"**{contract.method} `{contract.path}`** · 认证 `{contract.auth}` · 分页 {'是' if contract.paginated else '否'}")
        param_text = "、".join(f"`{p}`" for p in contract.params) if contract.params else "无"
        st.markdown(f"**允许参数**：{param_text}")
        if contract.notes:
            for note in contract.notes:
                st.markdown(f"- {note}")

    with st.expander("缓存与一致性快照", expanded=False):
        st.caption(
            f"ERP 查询缓存：{services['erp_cache'].stats()}；"
            f"选品缓存 TTL：{settings.selection_cache_ttl_seconds}s；"
            f"一致性快照数量：{len(services['snapshots'].list())}"
        )
        if st.button("清空 ERP 查询缓存"):
            adapter.invalidate_cache()
            st.success("ERP 查询缓存已清空。")


def render_rules_page() -> None:
    st.header("规则引擎金样自检")
    st.caption("离线确定性计算（不调用 ERP / LLM），使用规格说明书 §17 的课堂样例与验收锚点。")
    checks = run_golden_selfcheck()
    passed = sum(1 for c in checks if c.passed)
    col1, col2 = st.columns(2)
    col1.metric("金样检查项", len(checks))
    col2.metric("通过", f"{passed}/{len(checks)}")
    if passed == len(checks):
        st.success(f"全部 {len(checks)} 项金样自检通过。")
    else:
        st.error(f"存在 {len(checks) - passed} 项未通过，请查看明细。")
    rows = [
        {"验收编号": c.code, "验收项": c.item, "期望": c.expected, "实际结果": c.actual, "结论": c.passed and "PASS" or "FAIL"}
        for c in checks
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption("控制面与规则引擎为确定性计算；写侧不启用、付款始终拒绝、关键决策人工把关。")


_DECISION_METRIC_LABELS = (
    ("daily_avg", "日均销量（件/天）", "过去 30 天窗口净销量 ÷ 窗口天数（剔除取消）"),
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


def _render_replenishment_result(services: dict[str, Any]) -> None:
    run = st.session_state.get("repl_run")
    if run is None:
        return
    agent = services["agent"]
    m = run.decision_metrics
    facts = run.inventory_facts

    st.divider()
    st.subheader("决策结果")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("状态", run.status, run.stop_code or "")
    c2.metric("建议补货量", "未知" if m.get("suggested_qty") is None else f"{m['suggested_qty']} 件")
    c3.metric("货值", "未知" if m.get("cargo_value") is None else f"¥{m['cargo_value']}")
    c4.metric("审批路由", "未知" if not m.get("approval_route") else str(m["approval_route"]))

    if run.stopped:
        st.error(f"已停止（{run.stop_code}）：{run.stop_message}")

    st.markdown("#### 决策计算链（口径：`docs/02_replenishment_decision_parameters.md`）")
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
    st.caption("净缺口只扣可售 on_hand + fba + 有效在途；reserved 与 unavailable 仅作账面参照，不扣减。")

    st.markdown("#### Pipeline 步骤与检查点")
    st.dataframe(
        pd.DataFrame([{"步骤": s.name, "状态": s.status, "说明": s.detail} for s in run.steps]),
        hide_index=True, width="stretch",
    )
    st.caption(f"检查点：{run.checkpoint_state} · run_id={run.run_id} · 幂等键={run.idempotency_key}")

    if run.supplier_selection and run.supplier_selection.ranked:
        st.markdown("#### 供应商合规过滤与加权评分")
        srows = [
            {
                "排名": s.rank,
                "供应商": s.supplier_code,
                "名称": s.supplier_name,
                "报价": str(s.price),
                "交期(天)": s.lead_days,
                "MOQ": s.moq,
                "质量备注": s.quality_note or "—",
                "价格分": str(s.price_score),
                "交期分": str(s.lead_score),
                "质量分": str(s.quality_score),
                "MOQ分": str(s.moq_score),
                "综合分": str(s.composite_score),
                "推荐": "推荐" if s.rank == 1 else "",
            }
            for s in run.supplier_selection.ranked
        ]
        st.dataframe(pd.DataFrame(srows), hide_index=True, width="stretch")
        if run.supplier_selection.excluded_non_compliant:
            st.caption(f"合规剔除：{', '.join(run.supplier_selection.excluded_non_compliant)}")
        for reason in run.supplier_selection.reasons:
            st.markdown(f"- {reason}")

    if run.draft_receipt or run.approval or run.tracking:
        st.markdown("#### 采购草稿、审批单与到货跟踪")
        info = {
            "草稿回执": run.draft_receipt.receipt_id if run.draft_receipt else None,
            "草稿内容": dict(run.draft_receipt.payload) if run.draft_receipt else None,
            "审批单": run.approval.request_id if run.approval else None,
            "审批状态": run.approval.state.value if run.approval else None,
            "审批链": list(run.approval.required_approvers) if run.approval else None,
            "已批准": list(run.approval.approved_by) if run.approval else None,
            "到货跟踪": run.tracking,
            "写侧状态": "未启用：仅本地草稿与审批单，不向 ERP 生成真实采购单",
        }
        st.json(info, expanded=False)

    # 审批与检查点恢复（FR-032 / FR-035）
    if run.status in ("PENDING_APPROVAL", "APPROVED"):
        st.markdown("#### 人工审批与恢复（写侧不启用）")
        col_a, col_b = st.columns(2)
        with col_a:
            approver = st.text_input("审批人（须在审批链内）", key="repl-approver", value="采购经理")
            if st.button("批准", key="repl-approve"):
                try:
                    st.session_state["repl_run"] = agent.approve(run.run_id, approver=approver)
                    st.rerun()
                except Exception as exc:  # noqa: BLE001 - 界面展示可读错误
                    st.error(f"{type(exc).__name__}: {exc}")
        with col_b:
            reason = st.text_input("驳回原因", key="repl-reject-reason", value="")
            if st.button("驳回", key="repl-reject"):
                try:
                    st.session_state["repl_run"] = agent.reject(run.run_id, actor=run.role, reason=reason)
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")
        if run.status == "APPROVED":
            if st.button("resume（本地回执，不写 ERP）", key="repl-resume"):
                try:
                    st.session_state["repl_run"] = agent.resume(run.run_id, role=run.role)
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")

    with st.expander("自然语言解释（确定性拼装，只解释不演算）", expanded=True):
        st.write(run.explanation)

    with st.expander("动作账本（policy_version 盖章）", expanded=False):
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

    with st.expander("数据来源与口径证据", expanded=False):
        st.json(run.evidence, expanded=False)


def render_replenishment_page(services: dict[str, Any]) -> None:
    spec = AGENT_SPECS["自动补货 Agent"]
    settings = services["settings"]
    st.header("自动补货 Agent")
    st.write(spec["goal"])
    st.info(spec["note"])

    source = st.radio(
        "数据源",
        options=["演示 SKU（参数说明 §三 TEE-RD-S @ 2026-03-31）", "真实 ERP（只读 GET）", "离线金样 JSON"],
        key="repl-source", horizontal=True,
    )
    c1, c2, c3 = st.columns(3)
    with c1:
        sku = st.text_input("SKU", key="repl-sku", value=DEMO_SKU)
    with c2:
        as_of = st.date_input("观察日 (as_of)", key="repl-as-of", value=DEMO_AS_OF)
    with c3:
        budget = st.number_input("预算 CNY", key="repl-budget", value=float(DEMO_BUDGET), min_value=0.0, step=1000.0)
    c4, c5, c6 = st.columns(3)
    with c4:
        idempotency_key = st.text_input("幂等键（留空自动生成）", key="repl-idem", value="")
    with c5:
        role = st.selectbox("角色（RBAC）", options=["planner", "buyer", "viewer"], key="repl-role")
    with c6:
        autonomy = st.selectbox("自治档", options=["semi", "autonomous", "assist"], key="repl-autonomy")

    if source.startswith("真实 ERP"):
        safety = st.number_input("安全天数（0 = 按 ERP /replenishment）", key="repl-safety", value=0, min_value=0, step=1)
        if not settings.erp_credentials_ready():
            st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")
    else:
        safety = 0

    if st.button("运行自动补货 Agent（只读 + 本地草稿）", key="repl-run"):
        with st.spinner("正在按确定性规则计算..."):
            try:
                if source.startswith("演示 SKU"):
                    inputs = build_demo_inputs(budget_limit=budget)
                elif source.startswith("离线金样"):
                    inputs = build_golden_inputs(
                        services["golden_store"], sku=sku, as_of=as_of,
                        budget_limit=budget, safety_days=int(safety) or None,
                    )
                else:
                    inputs = build_erp_inputs(
                        services["adapter"], sku=sku, as_of=as_of, budget_limit=budget,
                        safety_days_override=int(safety) or None,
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

    _render_replenishment_result(services)

    with st.expander("依赖的 ERP 接口契约（只读）", expanded=False):
        for key in spec["contracts"]:
            contract = get_contract(key)
            note = f"；{'；'.join(contract.notes)}" if contract.notes else ""
            st.markdown(f"- `{contract.method} {contract.path}`（{contract.name}）{note}")


def main() -> None:
    st.set_page_config(page_title="跨境电商 Agent 平台", layout="wide")
    services = get_services()
    settings = services["settings"]

    with st.sidebar:
        st.title("跨境电商 Agent 平台")
        st.caption("红框 7 Agent 首期 · Phase 3 自动补货已上线（写侧不启用）")
        pages = [SYSTEM_PAGE, RULES_PAGE, *AGENT_SPECS.keys()]
        selected = st.radio("导航", options=pages, label_visibility="collapsed")
        st.divider()
        st.caption("关键决策人工把关 · 写侧不启用 · 缺数据即停")

    if selected == SYSTEM_PAGE:
        render_system_page(services)
    elif selected == RULES_PAGE:
        render_rules_page()
    elif selected == "自动补货 Agent":
        render_replenishment_page(services)
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "写侧不启用"
        )
    else:
        render_agent_page(selected, AGENT_SPECS[selected])
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "写侧不启用"
        )


if __name__ == "__main__":
    main()
