"""Streamlit 工作台（3 Agent 首期）。

启动：streamlit run src/interface/streamlit_app.py
- 工作台首页：3 个 Agent 卡片与快捷任务入口、待审批预览、最近运行（跨 Agent 运行索引）；
- 智能供应链 Agent：按规格 §7.2 四场景重建（补货数量决策 / 采购计划 / 采购执行 / 端到端闭环与断点恢复）+ 辅助页签（销量预测与库存优化、审计看板与策略版本）；
- 选品分析 Agent：九步调研 Pipeline + 智能助手（意图识别/单工具/通用问答）+ 图表与实时阶段状态；
- 财务对账 Agent：口径与扣费范围 / SKU 利润桥（含报表口径穿透与敏感性）/ 结算对账 / 月末回刷与历史四个页签；
- 审批中心：集中处理采购单审批（approver 鉴权、驳回、resume 权威校验 + 本地打桩写回 + 到货跟踪）；
- 全局审计：3 Agent 运行记录 + 智能供应链动作账本过滤聚合与统一 JSON 导出；
- 规则金样自检：离线运行 20 项 ACC 金样；
- 系统页可执行真实只读自检：health / 认证 / me / 27 个只读 GET 接口探测；
- 写回：审批通过后写 PO（FR-027/028/029）——按 OpenAPI v5.1.0 接入 `POST /api/v1/purchase-orders` 与作废流程，
  写侧默认关闭时使用本地打桩（erp_written=False 明示）；开启写侧时真实写入 ERP 并返回 ERP 单据号；
  本地状态（账本/草稿/检查点/策略版本/财务运行记录/运行索引）落盘 data/state（APP_STATE_DIR 可覆盖）。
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
from src.adapters.erp_contracts import CONTRACTS  # noqa: E402
from src.adapters.llm_client import build_llm  # noqa: E402
from src.adapters.purchase_order_writer import ErpPurchaseOrderWriter  # noqa: E402
from src.agents.product_research import build_default_agent  # noqa: E402
from src.agents.product_research_router import ProductResearchRouter  # noqa: E402
from src.agents.finance import FinanceAgent  # noqa: E402
from src.interface.finance_page import FINANCE_GOAL, FINANCE_NOTE, render_finance_page  # noqa: E402
from src.interface.product_research_page import render_product_research_page  # noqa: E402
from src.interface.theme import inject_theme  # noqa: E402
from src.interface.write_side import (  # noqa: E402
    WRITE_SIDE_SESSION_KEY,
    write_mode_label,
    write_side_note,
    write_side_state,
)
from src.interface.supply_chain_page import render_replenishment_page  # noqa: E402
from src.interface.workbench_pages import (  # noqa: E402
    APPROVAL_PAGE,
    AUDIT_PAGE,
    HOME_PAGE,
    NAV_KEY,
    PENDING_NAV_KEY,
    render_approval_page,
    render_audit_page,
    render_home_page,
)
from src.agents.replenishment import CheckpointStore, ReplenishmentAgent  # noqa: E402
from src.config import GOLDEN_DIR, load_settings  # noqa: E402
from src.control.approvals import ApprovalMachine  # noqa: E402
from src.control.ledger import ActionLedger  # noqa: E402
from src.control.policy import PolicyRegistry  # noqa: E402
from src.domain.errors import ERPAuthError, ERPTransportError  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402
from src.observability import configure_metrics, metrics_summary  # noqa: E402
from src.repositories.memory import GoldenJsonStore, MemoryDraftRepository  # noqa: E402
from src.repositories.snapshot import SnapshotStore, TTLCache  # noqa: E402
from src.repositories.state_store import JsonStateStore  # noqa: E402
from src.rules.golden import run_golden_selfcheck  # noqa: E402

SYSTEM_PAGE = "系统状态与接口探测"
RULES_PAGE = "规则引擎金样自检"

AGENT_SPECS: dict[str, dict[str, Any]] = {
    "智能供应链 Agent": {
        "goal": "面向亚马逊 FBA 自动补货场景，按「补货数量决策 → 采购计划（供应商选择）→ 采购执行（下单与审批）→ 端到端闭环与断点恢复」四段场景组织，将何时补、补多少、找谁买做到可复算、可审计、可人工把关。",
        "note": (
            "已按规格 §7.2 四场景重建（FR-019~041）：①补货数量决策（确定性公式、停止条件、在途抵扣、活动峰值剔除、"
            "审批路由与策略判定分离、Pipeline 步骤、自然语言解释、动作账本）；②采购计划（合规硬过滤、四维加权评分、"
            "推荐理由、采购计划与审批路由，只出计划不建 PO）；③采购执行（PO 草稿、控制面风险分级/自治矩阵、审批状态机与"
            "角色鉴权、审批通过后权威校验 + 写回（写侧关闭时本地打桩 erp_written=False，开启时真实写入 ERP）+ 到货跟踪）；"
            "④端到端闭环（一键跑通、检查点、resume 续跑、到货确认）。辅助页签保留销量预测、库存优化与审计看板/策略版本。"
            "账本/草稿/检查点/策略版本持久化到 data/state。"
        ),
        "contracts": [
            "replenishment", "products", "supplier_quotes", "suppliers", "inventory",
            "stock_balances", "stock_transfers", "shipments", "sales_orders",
            "purchase_orders", "approvals", "inventory_aging",
        ],
        "fields": [
            {"label": "SKU", "name": "sku", "type": "text", "placeholder": "如 DRS-RD-S"},
            {"label": "观察日 (as_of)", "name": "as_of", "type": "date", "default": date(2026, 11, 29)},
            {"label": "幂等键", "name": "idempotency_key", "type": "text", "help": "同键换数量将停止并报 idempotency_conflict"},
            {"label": "角色", "name": "role", "type": "select", "options": ["planner", "buyer", "viewer"]},
        ],
    },
    "选品分析 Agent": {
        "goal": "输入品类关键词，完成 9 步调研 Pipeline 并输出带来源、证据、置信度、更新时间的结构化报告。",
        "note": (
            "已上线：双页签（九步选品调研 / 智能助手）。九步 Pipeline、两项终止规则（趋势下行、利润率低于目标线）、"
            "五维评分（附各维度得分理由）与结构化报告（含下一步行动建议）；意图识别 11 类与路由（完整调研 / 单工具 / "
            "通用问答，单工具失败降级问答；11 个文档模拟问题可一键填入）；Web 实时九步步骤条与图表；"
            "数据为真实只读抓取（Amazon 搜索/详情/搜索建议、Google Trends、1688 频道页）；"
            "评论优先取 ERP customer-voice（按商品 SKU 匹配，无匹配回退公开评论页抓取，遇登录/风控拦截不绕过并显式回退星级分布 + Customers say 摘要）；"
            "供应商额外补充 ERP supplier-quotes（交期/有效期/版本，保留原币种）；Alibaba 国际站本期未接入；"
            "关键词联想词不可用时按 FR-009 预设扩展词兜底并标 Low）；搜索量/CPC/预估月销/类目规模为估算并已标注。"
        ),
        "contracts": ["products", "sales_orders", "sales_report", "dashboard", "supplier_quotes", "suppliers"],
        "fields": [
            {"label": "品类关键词", "name": "keyword", "type": "text", "placeholder": "如 women casual clothing"},
            {"label": "目标站点", "name": "site", "type": "select", "options": ["US", "UK", "DE", "JP", "CA"]},
            {"label": "报告语言", "name": "language", "type": "select", "options": ["中文", "English"]},
        ],
    },
    "财务对账 Agent": {
        "goal": FINANCE_GOAL,
        "note": FINANCE_NOTE,
        "contracts": [
            "sales_orders", "sales_report", "exchange_rates", "exchange_rates_history",
            "commercial_invoices", "accounts_receivable", "accounts_payable", "ad_traffic", "sales_returns",
        ],
        "fields": [
            {"label": "SKU", "name": "sku", "type": "text", "placeholder": "如 TEE-RD-XL"},
            {"label": "开始日期", "name": "date_from", "type": "date", "default": date(2025, 12, 1)},
            {"label": "结束日期", "name": "date_to", "type": "date", "default": date(2025, 12, 7)},
        ],
    },
}


@st.cache_resource(show_spinner=False)
def get_services() -> dict[str, Any]:
    configure_logging()
    settings = load_settings()
    configure_metrics(settings.state_dir / "metrics.jsonl")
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
    state_store = JsonStateStore(settings.state_dir)
    # 启动时按条数上限归档旧状态（移到 _archive，不删除；未决审批/未完成检查点及其草稿受保护）
    try:
        state_store.prune(settings.state_retention_max_items)
    except Exception:  # noqa: BLE001 - 归档失败不阻断服务启动
        pass
    ledger = ActionLedger(store=state_store)
    drafts = MemoryDraftRepository(store=state_store)
    checkpoints = CheckpointStore(store=state_store)
    policy_registry = PolicyRegistry(store=state_store, ledger=ledger)
    # 写侧：默认关闭（本地打桩）。ERP_WRITE_SIDE_ENABLED=true 为部署级开关（装配期生效）；
    # 页面级受控开关在 resume 时按会话传入写入器，不改动共享的 Agent 实例。
    purchase_writer = None
    if settings.write_side_enabled and settings.erp_credentials_ready():
        purchase_writer = ErpPurchaseOrderWriter(client, purchase_user="planner")
    agent = ReplenishmentAgent(
        ledger=ledger,
        approvals=ApprovalMachine(),
        drafts=drafts,
        policy_registry=policy_registry,
        checkpoints=checkpoints,
        write_side_enabled=settings.write_side_enabled,
        purchase_writer=purchase_writer,
        run_store=state_store,
    )
    research_agent = build_default_agent(
        cache_ttl_seconds=settings.selection_cache_ttl_seconds, run_store=state_store,
        erp=adapter if settings.erp_credentials_ready() else None,
    )
    research_llm = build_llm(settings)
    research_router = ProductResearchRouter(
        research_agent,
        llm=research_llm,
        default_marketplace=settings.default_site,
        default_target_margin_pct=settings.default_target_margin_pct,
    )
    finance_agent = FinanceAgent(state_store=state_store)
    return {
        "settings": settings,
        "client": client,
        "adapter": adapter,
        "erp_cache": erp_cache,
        "selection_cache": TTLCache(ttl_seconds=settings.selection_cache_ttl_seconds),
        "snapshots": SnapshotStore(),
        "state_store": state_store,
        "ledger": ledger,
        "drafts": drafts,
        "checkpoints": checkpoints,
        "agent": agent,
        "golden_store": GoldenJsonStore(GOLDEN_DIR),
        "research_agent": research_agent,
        "research_llm": research_llm,
        "research_router": research_router,
        "finance_agent": finance_agent,
    }


def _friendly_error(exc: Exception, settings: Any) -> tuple[str, str | None]:
    raw = scrub(f"{type(exc).__name__}: {exc}", secrets=(settings.erp_app_secret, settings.llm_api_key))
    hint = None
    if isinstance(exc, ERPAuthError):
        hint = "请检查 ERP_APP_ID / ERP_APP_SECRET 是否正确（凭据只从环境变量读取）。"
    elif isinstance(exc, ERPTransportError):
        hint = "请检查网络连通性；测试环境模拟 ERP 为自签名证书，需 ERP_VERIFY_SSL=false。"
    return raw, hint


def render_system_page(services: dict[str, Any]) -> None:
    settings = services["settings"]
    client: ERPClient = services["client"]
    adapter: ERPAdapter = services["adapter"]
    state = write_side_state(settings, session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY))

    st.header("系统状态与接口探测")
    st.caption(write_side_note(settings, session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY)))
    st.caption("凭据仅来自环境变量，界面不回显。")

    col1, col2, col3 = st.columns(3)
    col1.metric("已登记契约", len(CONTRACTS))
    col2.metric("只读 GET 接口", len([c for c in CONTRACTS if c.method == "GET"]))
    if state["mode"] == "erp":
        col3.metric("写侧状态", "已开启（真实写入）")
    elif state["enabled"]:
        col3.metric("写侧状态", "已开启（凭据未就绪）")
    else:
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
        probe_count = len([c for c in CONTRACTS if c.method == "GET"])
        if st.button(f"探测全部只读 GET 接口（{probe_count} 个，真实调用 ERP）"):
            with st.spinner(f"正在按契约最小参数探测 {probe_count} 个只读接口..."):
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

    with st.expander("可观测性指标（运行 / ERP / LLM 耗时与失败率）", expanded=False):
        summary = metrics_summary()
        if summary:
            st.dataframe(pd.DataFrame([
                {
                    "类别": r["category"],
                    "指标": r["name"],
                    "调用次数": r["calls"],
                    "失败次数": r["errors"],
                    "失败率%": r["error_rate_pct"],
                    "平均耗时(ms)": r["avg_ms"],
                    "最大耗时(ms)": r["max_ms"],
                    "最近时间(UTC)": r["last_ts"],
                }
                for r in summary
            ]), hide_index=True, width="stretch")
        else:
            st.caption("暂无指标记录：运行补货/选品或调用 ERP / LLM 后自动写入 data/state/metrics.jsonl。")
        st.caption("仅记录分类、名称、耗时、状态与非敏感元数据；不含请求体、响应体与凭据。")
        counts = services["state_store"].state_counts()
        st.caption(
            f"状态目录保留上限：每类 {settings.state_retention_max_items} 条"
            f"（0=不限；超限在启动时归档到 data/state/_archive/，未决审批与关联草稿受保护）；"
            f"当前 runs {counts['runs']} / checkpoints {counts['checkpoints']} / "
            f"finance_runs {counts['finance_runs']} / drafts {counts['drafts']}；"
            f"已归档 {counts['runs_archived']} / {counts['checkpoints_archived']} / "
            f"{counts['finance_runs_archived']} / {counts['drafts_archived']}。"
        )
        st.caption("命令行：python scripts/prune_state.py --stats | --dry-run | --max-items N")

    with st.expander("运行时配置（已脱敏）", expanded=False):
        rows = [{"配置项": k, "值": str(v)} for k, v in settings.public_summary().items()]
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        if settings.write_side_enabled and settings.erp_credentials_ready():
            st.caption(
                "ERP_WRITE_SIDE_ENABLED=true：审批通过后会把采购单真实写入 ERP"
                "（POST /api/v1/purchase-orders，幂等键复用既有单据），回执 erp_written=True、运行状态 EXECUTED。"
            )
        elif settings.write_side_enabled:
            st.caption("ERP_WRITE_SIDE_ENABLED=true 但 ERP 凭据未就绪：写回仍使用本地打桩（erp_written=False）。")
        else:
            st.caption("写侧未启用（ERP_WRITE_SIDE_ENABLED=false）：采购单写回为本地打桩，回执 erp_written=False，不产生真实 ERP 写入。")

    with st.expander("28 接口契约台账（只读）", expanded=False):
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


def _render_write_side_switch(settings: Any) -> None:
    """侧栏写侧开关（会话级，默认关闭）。

    开启前明确告知：真实写入 ERP 会产生不可撤销的采购单；凭据未就绪时不允许开启。
    """
    state = write_side_state(settings, session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY))
    with st.expander("ERP 写侧（采购单真实写入）", expanded=False):
        if state["env_enabled"]:
            st.info("部署级开关已开启（ERP_WRITE_SIDE_ENABLED=true）：审批通过后真实写入 ERP 采购单。")
        else:
            st.caption("默认关闭：采购单写回为本地打桩（erp_written=False），不产生真实 ERP 写入。")
            enabled = st.checkbox(
                "本会话开启真实 ERP 写回",
                value=bool(st.session_state.get(WRITE_SIDE_SESSION_KEY)),
                key=WRITE_SIDE_SESSION_KEY,
                disabled=not settings.erp_credentials_ready(),
                help=(
                    "开启后，审批通过并执行 resume 时会把采购单真实写入 ERP"
                    "（POST /api/v1/purchase-orders，幂等键命中则复用既有单据）；"
                    "产生的采购单需在 ERP 侧作废清理。仅本会话有效。"
                ),
            )
            if enabled and not settings.erp_credentials_ready():
                st.warning("ERP 凭据未就绪（ERP_APP_ID / ERP_APP_SECRET），无法开启真实写回。")
        st.caption(write_side_note(settings, session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY)))


def main() -> None:
    st.set_page_config(page_title="跨境电商 Agent 平台", layout="wide")
    inject_theme()  # 全局界面美化（仅样式，不改功能与控件 key）
    services = get_services()
    settings = services["settings"]

    with st.sidebar:
        st.title("跨境电商 Agent 平台")
        st.caption("3 Agent 首期 · 智能供应链 / 选品分析 / 财务对账")
        pages = [HOME_PAGE, *AGENT_SPECS.keys(), APPROVAL_PAGE, AUDIT_PAGE, RULES_PAGE, SYSTEM_PAGE]
        # 页面内跳转：在创建 radio 之前消费待跳转目标，避免修改已实例化控件的 session_state
        pending_page = st.session_state.pop(PENDING_NAV_KEY, None)
        if pending_page in pages:
            st.session_state[NAV_KEY] = pending_page
        selected = st.radio("导航", options=pages, key=NAV_KEY, label_visibility="collapsed")
        st.divider()
        st.caption("关键决策人工把关 · ERP 只读契约已接入")
        _render_write_side_switch(settings)

    if selected == HOME_PAGE:
        render_home_page(services)
    elif selected == APPROVAL_PAGE:
        render_approval_page(services)
    elif selected == AUDIT_PAGE:
        render_audit_page(services)
    elif selected == SYSTEM_PAGE:
        render_system_page(services)
    elif selected == RULES_PAGE:
        render_rules_page()
    elif selected == "智能供应链 Agent":
        render_replenishment_page(services, spec=AGENT_SPECS["智能供应链 Agent"])
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            + write_mode_label(
                write_side_state(settings, session_flag=st.session_state.get(WRITE_SIDE_SESSION_KEY))["mode"]
            )
        )
    elif selected == "选品分析 Agent":
        render_product_research_page(services, spec=AGENT_SPECS["选品分析 Agent"])
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "选品为只读分析（不写 ERP）"
        )
    elif selected == "财务对账 Agent":
        render_finance_page(services)
        st.caption(
            f"当前环境：数据目录 {settings.state_dir} · 财务口径版本 fin-caliber-2026.12 · "
            "只读分析（不写 ERP / 不发起争议 / 不改账务 / 不改退款）"
        )


if __name__ == "__main__":
    main()
