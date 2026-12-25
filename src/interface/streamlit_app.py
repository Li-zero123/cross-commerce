"""Streamlit 工作台。

启动：streamlit run src/interface/streamlit_app.py
- 智能供应链 Agent：自动补货、销量预测、库存优化、审计看板（含策略版本）四个页签；
- 选品分析 Agent：九步调研 Pipeline + 智能助手（意图识别/单工具/通用问答）+ 图表与实时阶段状态；
- 财务对账 Agent：口径与扣费范围 / SKU 利润桥（含报表口径穿透与敏感性）/ 结算对账 / 月末回刷与历史四个页签；
- 广告经营 / 智能售后客服：骨架页（计算在后续批次实现）；
- 系统页可执行真实只读自检：health / 认证 / me / 25 个只读 GET 接口探测；
- 写回：审批通过后写 PO（FR-027/028/029）——ERP 已实测 26 个接口全部只读，无采购写接口，按 ACC-015 使用本地打桩（erp_written=False 明示）；本地状态（账本/草稿/检查点/策略版本/财务运行记录）落盘 data/state（APP_STATE_DIR 可覆盖）。
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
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
from src.adapters.llm_client import build_llm  # noqa: E402
from src.agents.product_research import (  # noqa: E402
    ResearchRequest,
    build_default_agent,
    suggest_reference_params,
)
from src.agents.product_research_router import ProductResearchRouter  # noqa: E402
from src.agents.finance import FinanceAgent  # noqa: E402
from src.agents.inventory_optimization import (  # noqa: E402
    build_erp_inventory_inputs,
    build_golden_inventory_inputs,
    run_inventory_optimization,
)
from src.interface.finance_page import FINANCE_GOAL, FINANCE_NOTE, render_finance_page  # noqa: E402
from src.agents.replenishment import CheckpointStore, ReplenishmentAgent  # noqa: E402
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
from src.control.policy import PolicyRegistry, PolicyVersion  # noqa: E402
from src.domain.errors import ERPAuthError, ERPTransportError  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402
from src.repositories.memory import GoldenJsonStore, MemoryDraftRepository  # noqa: E402
from src.repositories.snapshot import SnapshotStore, TTLCache  # noqa: E402
from src.repositories.state_store import JsonStateStore  # noqa: E402
from src.rules.forecast import explain_forecast, forecast_sales  # noqa: E402
from src.rules.golden import run_golden_selfcheck  # noqa: E402
from src.rules.product_research import (  # noqa: E402
    DIMENSION_LABELS,
    FBA_FEE_BY_TIER,
    STAGE_LABELS,
    STAGES,
    parse_price,
)

SYSTEM_PAGE = "系统状态与接口探测"
RULES_PAGE = "规则引擎金样自检"

AGENT_SPECS: dict[str, dict[str, Any]] = {
    "智能供应链 Agent": {
        "goal": "覆盖自动补货、库存优化与销量预测：何时补、补多少、找谁买可复算、可审计、可人工把关，降低库存资金占用与缺货。",
                "note": "已上线四个页签：自动补货（补货公式、8 类停止条件、在途抵扣、活动峰值剔除、供应商评分、采购单 PO、审批与审批角色鉴权、检查点、动作账本；审批通过后 resume 做权威校验 + 写回（ERP 无采购写接口，为本地打桩 erp_written=False）+ 到货跟踪与只读实绩确认，失败短路 FAILED）、销量预测（确定性 7d/30d 基线 + 区间 + 置信度 + 疑似异常标注，可显式开启为补货目标库存输入）、库存优化（结构、账龄分桶[待核对单列]、周转与可售天数、滞销资金占用、只建议需人工确认）、审计看板（账本多维过滤聚合 + 策略版本登记/激活/回滚/跨版本复算，策略注册表持久化）。账本/草稿/检查点/策略版本持久化到 data/state。",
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
        "note": "已上线：9 步 Pipeline、两项终止规则、五维评分与报告关键假设；意图识别（11 类）与路由（完整调研/单工具/通用问答，单工具失败降级问答）；通用问答在配置 LLM_API_KEY 时由 LLM 回答，否则内置知识库降级并标注来源；CLI（python -m src.interface.cli）与 Web 图表/实时阶段状态。Amazon 搜索/商品详情/搜索建议、Google Trends、1688 频道页均为真实只读抓取（不绕过反爬）；评论文本来自 Amazon「Customers say」摘要，原始逐条评论需登录未抓取；搜索量/CPC/BSR 销量为估算并标注。",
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
    "智能售后客服 Agent": {
        "goal": "退货根因分析、带来源客服草稿与安全/合规升级；第一阶段人工辅助交互，审核后复制回消息中心。",
        "note": "Phase 1 仅骨架。RMA 流程、售后四数字、退货率低样本保护、引用核验与提示注入防护在 Phase 3 实现。",
        "contracts": ["sales_returns", "sales_orders", "audit_logs"],
        "fields": [
            {"label": "买家问题（从 Seller Central 复制）", "name": "buyer_message", "type": "textarea"},
            {"label": "订单号", "name": "order_sn", "type": "text"},
            {"label": "退货单状态", "name": "state", "type": "select", "options": ["全部", "draft", "authorized", "received", "refunded", "cancelled"]},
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
    state_store = JsonStateStore(settings.state_dir)
    ledger = ActionLedger(store=state_store)
    drafts = MemoryDraftRepository(store=state_store)
    checkpoints = CheckpointStore(store=state_store)
    policy_registry = PolicyRegistry(store=state_store, ledger=ledger)
    agent = ReplenishmentAgent(
        ledger=ledger,
        approvals=ApprovalMachine(),
        drafts=drafts,
        policy_registry=policy_registry,
        checkpoints=checkpoints,
        write_side_enabled=settings.write_side_enabled,
    )
    research_agent = build_default_agent(cache_ttl_seconds=settings.selection_cache_ttl_seconds)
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
            st.caption("ERP_WRITE_SIDE_ENABLED=true：ERP 未提供采购写接口，写回仍使用本地打桩（回执 erp_written=False），不产生真实 ERP 写入。")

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
    elif run.status == "FAILED":
        st.error(f"已失败（{run.stop_code}）：{run.stop_message}（FR-034 失败短路，未继续后续环节）")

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
    ev = run.evidence or {}
    if ev.get("activity_windows") or ev.get("activity_excluded_orders"):
        st.caption(
            f"活动峰值剔除：{ev.get('activity_calendar_note') or '已加载活动日历'}；"
            f"剔除 {ev.get('activity_excluded_orders', 0)} 单 / {ev.get('activity_excluded_units', 0)} 件"
            f"（活动：{'、'.join(ev.get('activity_windows') or []) or '—'}）。"
        )
    elif ev.get("activity_calendar"):
        st.caption(f"活动峰值剔除：{ev.get('activity_calendar')}")
    elif ev.get("activity_calendar_note"):
        st.caption(f"活动峰值剔除：{ev.get('activity_calendar_note')}")

    _render_forecast_summary(run.forecast)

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

    if run.draft_receipt or run.approval or run.tracking or getattr(run, "purchase_order", None):
        st.markdown("#### 采购草稿、采购单（PO）、审批单与到货跟踪")
        order = getattr(run, "purchase_order", None)
        info = {
            "草稿回执": run.draft_receipt.receipt_id if run.draft_receipt else None,
            "草稿内容": dict(run.draft_receipt.payload) if run.draft_receipt else None,
            "采购单 PO 号": order.po_no if order else None,
            "采购单状态": order.status if order else None,
            "采购单": {
                "sku": order.sku, "supplier_code": order.supplier_code, "quantity": order.quantity,
                "unit_price": str(order.unit_price), "cargo_value": str(order.cargo_value),
                "currency": order.currency, "approval_ref": order.approval_ref,
                "write_mode": order.write_mode, "write_receipt": order.write_receipt,
            } if order else None,
            "审批单": run.approval.request_id if run.approval else None,
            "审批状态": run.approval.state.value if run.approval else None,
            "审批链": list(run.approval.required_approvers) if run.approval else None,
            "已批准": list(run.approval.approved_by) if run.approval else None,
            "执行引用": run.approval.execution_ref if run.approval else None,
            "写回权威校验": (run.evidence or {}).get("write_authority_check"),
            "到货跟踪": run.tracking,
            "写回状态": "本地打桩写入（ERP 未提供采购写接口，erp_written=False，非真实 ERP 写入）",
        }
        st.json(info, expanded=False)

    # 审批与检查点恢复（FR-032 / FR-035）
    if run.status in ("PENDING_APPROVAL", "APPROVED"):
        st.markdown("#### 人工审批与恢复（审批角色鉴权 · 审批通过后写回并跟踪到货）")
        approval_role = st.selectbox(
            "审批角色（RBAC：仅 approver 可批准/驳回；planner/buyer/viewer 会被拒绝）",
            options=["approver", "planner", "buyer", "viewer"], key="repl-approval-role",
        )
        col_a, col_b = st.columns(2)
        with col_a:
            approver = st.text_input("审批人（须在审批链内）", key="repl-approver", value="采购经理")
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
            if st.button("resume（权威校验 + 写 PO 打桩 + 审批 EXECUTED + 到货跟踪）", key="repl-resume"):
                try:
                    st.session_state["repl_run"] = agent.resume(run.run_id, role="planner")
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(f"{type(exc).__name__}: {exc}")

    order = getattr(run, "purchase_order", None)
    if order is not None and order.po_no:
        st.markdown("##### 到货跟踪刷新（FR-037：scheduled / arrived）")
        receipt = order.write_receipt or {}
        st.caption(
            f"PO {order.po_no} 状态 {order.status}；写入模式 {order.write_mode}；"
            f"erp_written={bool(receipt.get('erp_written'))}；审批单 {run.approval.state.value if run.approval else '—'}"
        )
        tc1, tc2 = st.columns([2, 1])
        with tc1:
            check_day = st.date_input("检查日期（>= ETA 视为已到；不填按观察日）", key="repl-check-date", value=date.today())
        with tc2:
            st.markdown("&nbsp;")
            if st.button("刷新到货状态（只读 /purchase-orders）", key="repl-refresh-tracking"):
                try:
                    st.session_state["repl_run"] = agent.refresh_tracking(
                        run.run_id, check_date=check_day, erp=services["adapter"], role="viewer"
                    )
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


_SUPPLY_SOURCE_OPTIONS = [
    "演示 SKU（参数说明 §三 TEE-RD-S @ 2026-03-31）",
    "真实 ERP（只读 GET）",
    "离线金样 JSON",
]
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
    if source.startswith("演示 SKU"):
        return build_demo_inputs(budget_limit=budget, use_forecast=use_forecast)
    activities_file = services["settings"].activities_file
    if source.startswith("离线金样"):
        return build_golden_inputs(
            services["golden_store"], sku=sku, as_of=as_of,
            budget_limit=budget, safety_days=int(safety) or None, use_forecast=use_forecast,
            activities_file=activities_file,
        )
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
    settings = services["settings"]
    source = st.radio("数据源", options=_SUPPLY_SOURCE_OPTIONS, key="repl-source", horizontal=True, label_visibility="collapsed")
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

    use_forecast = st.checkbox(
        "目标库存使用销量预测基线（默认关闭：按规格最长窗口日均；辅助档 assist 下写操作 deny 不生成草稿）",
        key="repl-use-forecast",
    )
    include_shipments = False
    if source.startswith("真实 ERP"):
        safety = st.number_input("安全天数（0 = 按 ERP /replenishment）", key="repl-safety", value=0, min_value=0, step=1)
        include_shipments = st.checkbox(
            "尝试在途扫描（/shipments 无 SKU 过滤，仅按货件名含 SKU 匹配；默认保守不抵扣）",
            key="repl-include-shipments",
        )
        if not settings.erp_credentials_ready():
            st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")
    else:
        safety = 0

    if st.button("运行智能供应链 Agent（自动补货 · 只读 + 本地草稿）", key="repl-run"):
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

    _render_replenishment_result(services)

    with st.expander("依赖的 ERP 接口契约（只读）", expanded=False):
        for key in spec["contracts"]:
            contract = get_contract(key)
            note = f"；{'；'.join(contract.notes)}" if contract.notes else ""
            st.markdown(f"- `{contract.method} {contract.path}`（{contract.name}）{note}")


def _render_forecast_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.markdown("#### 销量预测（确定性基线：7d/30d 移动平均 + 区间假设，不训练 ML）")
    st.caption("预测结果供补货目标库存与库存优化可售天数引用，不直接触发下单；样本不足返回「未知/低置信」，不编造数值。")
    source = st.radio("数据源", options=_SUPPLY_SOURCE_OPTIONS, key="fc-source", horizontal=True)
    c1, c2, c3 = st.columns(3)
    with c1:
        sku = st.text_input("SKU", key="fc-sku", value=DEMO_SKU)
    with c2:
        as_of = st.date_input("观察日 (as_of)", key="fc-as-of", value=DEMO_AS_OF)
    with c3:
        budget = st.number_input("预算 CNY（构建输入用）", key="fc-budget", value=float(DEMO_BUDGET), min_value=0.0, step=1000.0)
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
    st.markdown("#### 库存优化（只读分析 + 只建议，不执行任何库存动作）")
    st.caption(
        "库存结构、账龄分桶、周转与可售天数、滞销资金占用与补货/清库/调拨/取证建议；"
        "账龄待核对/缺失单列且不计入滞销，缺成本或销量时金额与天数显示未知。"
    )
    source = st.radio(
        "数据源",
        options=["离线金样 JSON（DRS-RD-S）", "真实 ERP（只读 GET）"],
        key="inv-source", horizontal=True,
    )
    c1, c2, c3 = st.columns(3)
    with c1:
        sku = st.text_input("SKU", key="inv-sku", value="DRS-RD-S")
    with c2:
        as_of = st.date_input("观察日 (as_of)", key="inv-as-of", value=date(2026, 12, 29))
    with c3:
        safety = 0
        if source.startswith("真实 ERP"):
            safety = st.number_input("安全天数（0 = 按 ERP /replenishment）", key="inv-safety", value=0, min_value=0, step=1)
    if source.startswith("真实 ERP") and not settings.erp_credentials_ready():
        st.warning("未检测到 ERP 凭据，请配置 .env 中的 ERP_APP_ID / ERP_APP_SECRET。")

    if st.button("运行库存优化分析（只读，不执行动作）", key="inv-run"):
        with st.spinner("正在读取库存、账龄与销量并计算..."):
            try:
                if source.startswith("离线金样"):
                    inputs = build_golden_inventory_inputs(
                        services["golden_store"], sku=sku, as_of=as_of, safety_days=int(safety) or None,
                    )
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
    st.markdown("#### 审计看板（FR-040：动作账本多维过滤与聚合）")
    st.caption("账本记录含动作类型、对象、风险等级、结果、审批引用、幂等键、策略版本、时间戳；时间过滤仅作用于带 created_at 的记录。")
    all_records = ledger.all_records()
    if not all_records:
        st.caption("动作账本暂无记录：先在「自动补货」页签运行一次智能供应链 Agent。")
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


def render_replenishment_page(services: dict[str, Any]) -> None:
    spec = AGENT_SPECS["智能供应链 Agent"]
    st.header("智能供应链 Agent")
    st.caption("已上线：自动补货 · 销量预测 · 库存优化 · 审计看板（写回按 ACC-015 本地打桩；规则确定性可复算）")
    st.write(spec["goal"])
    st.info(spec["note"])
    tab_repl, tab_forecast, tab_stock, tab_audit = st.tabs(["自动补货", "销量预测", "库存优化", "审计看板"])
    with tab_repl:
        _render_replenishment_tab(services, spec)
    with tab_forecast:
        _render_forecast_tab(services)
    with tab_stock:
        _render_inventory_tab(services)
    with tab_audit:
        _render_audit_tab(services)


def _render_research_stage(stage: Any) -> None:
    partial_status = (
        stage.data.get("text_analysis_status")
        if stage.status == "ok" and isinstance(stage.data, dict) else None
    )
    if partial_status == "degraded":
        badge = "部分接入 · 文本洞察降级"
    elif partial_status == "partial":
        badge = "部分接入 · 摘要未命中词典"
    else:
        badge = {"ok": "已完成", "degraded": "显式降级 · Low 置信度",
                 "aborted": "触发终止", "skipped": "提前终止跳过"}.get(stage.status, stage.status)
    cache_tag = " · 缓存命中" if stage.cached else ""
    label = f"{STAGE_LABELS.get(stage.stage, stage.stage)} · {badge}{cache_tag}"
    with st.expander(label, expanded=(stage.status in ("degraded", "aborted") or partial_status in ("degraded", "partial"))):
        if stage.degraded:
            st.warning(f"{stage.missing_reason}（不编造数据，未参与综合评分）")
        if stage.status == "skipped":
            st.caption(stage.missing_reason)
            return
        d = stage.data
        if stage.stage == "market_overview":
            def _cell(value: Any) -> str:
                return "未知" if value is None else str(value)
            ps = d.get("price_stats") or {}
            rs = d.get("rating_stats") or {}
            cs = d.get("review_stats") or {}
            rows = [
                {"指标": "样本数", "值": _cell(d.get("sample_size"))},
                {"指标": "搜索结果总数（约）", "值": _cell(d.get("total_results"))},
                {"指标": "价格均值 / 中位数", "值": f"{_cell(ps.get('mean'))} / {_cell(ps.get('median'))}"},
                {"指标": "价格区间", "值": f"{_cell(ps.get('min'))} ~ {_cell(ps.get('max'))}"},
                {"指标": "评分均值", "值": _cell(rs.get("mean"))},
                {"指标": "评论数中位数", "值": _cell(cs.get("median"))},
                {"指标": "品牌数 / Top3 集中度",
                 "值": (f"{d.get('brand_count')} / {d.get('brand_concentration')}%"
                        if d.get("brand_concentration") is not None else "未知（无品牌字段）")},
                {"指标": "新品占比（启发式）", "值": f"{_cell(d.get('new_product_ratio'))}%"},
            ]
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
            st.caption(d.get("brand_note", ""))
            st.caption(d.get("new_product_basis", ""))
            if d.get("total_results_basis"):
                st.caption(d["total_results_basis"])
        elif stage.stage == "trend":
            c1, c2, c3 = st.columns(3)
            c1.metric("趋势方向", str(d.get("direction")))
            c2.metric("前后半段均值变化", f"{d.get('growth')}%" if d.get("growth") is not None else "未知")
            c3.metric("峰值月份", ", ".join(str(p.get("label")) for p in (d.get("peak_months") or [])) or "无")
            if d.get("series"):
                import plotly.express as px
                df = pd.DataFrame(d["series"])
                st.plotly_chart(px.line(df, x="date", y="value", title="Google Trends 相对热度"), width="stretch")
            if d.get("formula"):
                st.caption(f"计算依据：{d['formula']}")
        elif stage.stage == "competitor":
            def _cell(value: Any) -> str:
                return "未知" if value is None else str(value)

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
            for r in d.get("competitors") or []:
                parsed_price = parse_price(r.get("price"))
                if parsed_price is not None:
                    price_rows.append({
                        "竞品": str(r.get("asin") or r.get("title") or "")[:18],
                        "价格 USD": float(parsed_price),
                    })
            if len(price_rows) >= 2:
                st.caption("竞品价格图（USD，搜索卡片/详情页价格）")
                st.bar_chart(pd.DataFrame(price_rows), x="竞品", y="价格 USD", height=260)
        elif stage.stage == "review":
            c1, c2, c3 = st.columns(3)
            c1.metric("平均评分", str(d.get("avg_rating") or "未知"))
            c2.metric("评论样本数", str(d.get("review_samples", 0)))
            c3.metric("评论总计", str(d.get("review_total") if d.get("review_total") is not None else "未知"))
            dist = d.get("rating_distribution") or {}
            if dist and any("星" in str(k) for k in dist):
                st.caption("星级分布：" + "；".join(f"{k} {v}%" for k, v in dist.items()))
                sentiment = d.get("sentiment") or {}
                if sentiment:
                    s1, s2, s3 = st.columns(3)
                    s1.metric("正面占比（代理）", f"{sentiment.get('positive')}%")
                    s2.metric("中性占比（代理）", f"{sentiment.get('neutral')}%")
                    s3.metric("负面占比（代理）", f"{sentiment.get('negative')}%")
                    st.caption(d.get("sentiment_basis", ""))
                    star_rows = []
                    for k, v in dist.items():
                        if str(k).endswith("星"):
                            try:
                                star_rows.append({"星级": str(k), "占比 %": float(v)})
                            except (TypeError, ValueError):
                                continue
                    if star_rows:
                        st.caption("评论星级分布图（按评论数加权，%）")
                        st.bar_chart(pd.DataFrame(star_rows), x="星级", y="占比 %", height=240)
                    sent_rows = []
                    for label, key in (("正面", "positive"), ("中性", "neutral"), ("负面", "negative")):
                        try:
                            if sentiment.get(key) not in (None, ""):
                                sent_rows.append({"情感（星级代理）": label, "占比 %": float(sentiment[key])})
                        except (TypeError, ValueError):
                            continue
                    if sent_rows:
                        st.caption("评论情感比例图（星级代理，%）")
                        st.bar_chart(pd.DataFrame(sent_rows), x="情感（星级代理）", y="占比 %", height=240)
            elif dist:
                st.caption("评分分布：" + "；".join(f"{k} 星 {v} 个" for k, v in dist.items()))
            st.caption(d.get("rating_distribution_basis", ""))
            st.caption("文本洞察基于通用+品类关键词词典匹配 Amazon「Customers say」摘要，未命中不代表不存在问题。")
            if d.get("pros"):
                st.caption("高频好评点（来自 Amazon「Customers say」摘要关键词匹配）：")
                st.dataframe(pd.DataFrame([
                    {"好评点": p.get("label"), "命中关键词": ", ".join(p.get("keywords") or []),
                     "提及商品数": p.get("mentions")} for p in d.get("pros") or []
                ]), hide_index=True, width="stretch")
            if d.get("pains"):
                st.caption("高频痛点与改进建议：")
                st.dataframe(pd.DataFrame([
                    {"痛点": p.get("label"), "命中关键词": ", ".join(p.get("keywords") or []),
                     "提及商品数": p.get("mentions"), "改进建议": p.get("improvement")}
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
                f"低竞争词 {len(groups.get('low_competition') or [])} 个"
            )
            st.caption(d.get("estimate_note", ""))
        elif stage.stage == "supplier":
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
            c1, c2, c3 = st.columns(3)
            c1.metric("综合总分", d.get("total_score") or "未知")
            c2.metric("等级 / 建议", f"{d.get('grade')} / {d.get('action_label') or d.get('action')}")
            c3.metric("覆盖维度", f"{d.get('covered_dimensions')}/{d.get('total_dimensions')}")
            st.caption(d.get("coverage_note", ""))
            if d.get("missing_dimensions"):
                st.caption(f"缺失维度：{', '.join(d['missing_dimensions'])}")
            wrows = [{"维度": k, "得分": (d.get("dimension_scores") or {}).get(k), "权重": v}
                     for k, v in d.get("weights", {}).items()]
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
    st.caption("参考值来自实时采集的市场/货源样本，非平台官方建议价；FBA 尺寸档位与目标利润率请按商品实际与经营目标设置。")


_PROGRESS_LABELS = {
    "pending": "等待",
    "running": "运行中",
    "ok": "完成",
    "degraded": "失败（显式降级）",
    "aborted": "失败（触发终止）",
    "skipped": "跳过",
}


def _render_research_pipeline_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    c1, c2, c3 = st.columns(3)
    with c1:
        keyword = st.text_input("品类关键词", key="pr-keyword", value="pet water fountain")
    market_options = ["US", "UK", "DE", "JP", "CA"]
    default_market = settings.default_site if settings.default_site in market_options else "US"
    with c2:
        marketplace = st.selectbox(
            "目标站点", options=market_options, index=market_options.index(default_market), key="pr-market"
        )
    with c3:
        timeframe = st.selectbox("趋势时间范围", options=["3m", "6m", "12m", "5y"], index=2, key="pr-tf")

    st.caption(
        "售价/成本默认仅为演示值，不会随关键词自动变化；不同品类请点下面按钮按当前关键词实时采集参考值，或直接手动修改。"
    )
    if st.button(
        "按品类获取参考参数（采集市场售价与 1688 报价，填入售价/成本）",
        key="pr-suggest",
        on_click=_apply_reference_params,
        args=(services,),
        disabled=not bool(keyword.strip()),
    ):
        pass
    _render_reference_note(keyword.strip())

    c4, c5, c6 = st.columns(3)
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

    size_tier = st.selectbox(
        "FBA 尺寸档位（按商品实际尺寸重量选择，规则表查费率）",
        options=list(FBA_FEE_BY_TIER.keys()), key="pr-tier",
    )

    with st.expander("高级参数（采集抽样 / 1688 过滤 / 缓存）", expanded=False):
        c8, c9, c10 = st.columns(3)
        with c8:
            limit = st.number_input("采集商品条数", key="pr-limit", value=20, min_value=1, max_value=50, step=5)
        with c9:
            detail_limit = st.number_input("详情抽样数（BSR/评论/类目）", key="pr-detail", value=3, min_value=1, max_value=5, step=1)
        with c10:
            refresh = st.checkbox("刷新 6 小时缓存", key="pr-refresh", value=False)
        c11, c12 = st.columns(2)
        with c11:
            max_price_cny = st.number_input("1688 报价上限 (CNY，0=不限)", key="pr-maxprice", value=0.0, min_value=0.0, step=5.0)
        with c12:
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
                    supplier_max_price_cny=(str(max_price_cny) if max_price_cny > 0 else None),
                    supplier_max_moq=(int(max_moq) if max_moq > 0 else None),
                )
                stage_states = {stage_key: "pending" for stage_key in STAGES}
                stage_details: dict[str, str] = {}

                def _on_event(ev: dict[str, Any]) -> None:
                    key = str(ev.get("stage") or "")
                    if key not in stage_states:
                        return
                    stage_states[key] = str(ev.get("state") or "pending")
                    stage_details[key] = str(ev.get("detail") or "")
                    progress_box.dataframe(
                        pd.DataFrame([
                            {
                                "步骤": f"{i}. {STAGE_LABELS.get(k, k)}",
                                "状态": _PROGRESS_LABELS.get(stage_states[k], stage_states[k]),
                                "说明": stage_details.get(k, ""),
                            }
                            for i, k in enumerate(STAGES, 1)
                        ]),
                        hide_index=True, width="stretch",
                    )

                st.session_state["pr_run"] = services["research_agent"].run(req, on_event=_on_event)
                progress_box.empty()
            except Exception as exc:  # noqa: BLE001
                st.error(f"{type(exc).__name__}: {exc}")

    run = st.session_state.get("pr_run")
    if run is None:
        return

    st.divider()
    st.subheader("九步执行结果")
    degraded_count = sum(1 for s in run.stages if s.degraded)
    score_stage = run.stage("score")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("流程状态", run.status)
    c2.metric("显式降级步骤", f"{degraded_count}/9")
    c3.metric("综合总分", (score_stage.data.get("total_score") or "未评分") if score_stage else "未评分")
    c4.metric("缓存命中", len(run.cache_hits))
    if run.aborted_reason:
        st.warning(f"提前终止：{run.aborted_reason}")
    if run.cache_hits:
        st.caption(f"缓存命中：{', '.join(run.cache_hits)}（TTL 6 小时）")
    partials = [
        STAGE_LABELS.get(s.stage, s.stage) for s in run.stages
        if s.status == "ok" and isinstance(s.data, dict)
        and s.data.get("text_analysis_status") in ("degraded", "partial")
    ]
    if partials:
        st.caption(f"部分接入（评论文本洞察未完整）：{', '.join(partials)}")

    status_map = {"ok": "已完成", "degraded": "显式降级", "aborted": "触发终止", "skipped": "跳过"}
    step_rows = [
        {"步骤": f"{i}. {STAGE_LABELS.get(s.stage, s.stage)}", "状态": status_map.get(s.status, s.status),
         "置信度": s.confidence, "来源": s.source, "缓存": "是" if s.cached else "否"}
        for i, s in enumerate(run.stages, 1)
    ]
    st.dataframe(pd.DataFrame(step_rows), hide_index=True, width="stretch")
    for stage in run.stages:
        _render_research_stage(stage)

    with st.expander("结论与证据表（来源 / 证据 / 置信度 / 数据更新时间）", expanded=True):
        st.dataframe(pd.DataFrame(run.evidence_table), hide_index=True, width="stretch")
    with st.expander("Markdown 调研报告", expanded=False):
        st.markdown(run.report_markdown)
        st.download_button("下载报告 (.md)", data=run.report_markdown.encode("utf-8"),
                           file_name=f"选品调研报告_{run.keyword}.md", mime="text/markdown")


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


def _render_research_chat_tab(services: dict[str, Any]) -> None:
    settings = services["settings"]
    st.markdown("#### 用自然语言发起选品请求")
    st.caption(
        "规则优先识别 11 种意图（LLM 可用时仅对歧义问句辅助分类，失败回退规则）；"
        "完整调研走九步 Pipeline（结果同步到「九步选品调研」页签）；单工具只执行对应阶段并复用 6 小时缓存；"
        "无法识别或单工具失败按 FR-002 降级为通用问答。通用问答在配置 LLM_API_KEY 时由 LLM 回答，"
        "否则使用内置知识库并标注来源，不编造数据。"
    )
    llm_state = "已配置" if settings.llm_credentials_ready() else "未配置（问答走内置知识库）"
    st.caption(
        f"当前 LLM：{settings.resolved_llm_provider} / {llm_state}；默认站点 {settings.default_site}；"
        "CLI：python -m src.interface.cli"
    )
    text = st.text_area(
        "输入选品问题或指令",
        key="pr-chat-input",
        height=90,
        placeholder="例：完整调研 pet water fountain 美国站 / 趋势分析 pet water fountain 英国站 过去3个月 / 亚马逊选品需要注意什么？",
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
                f"附加参数：{json.dumps(resp.additional_params, ensure_ascii=False)}；" + extra_text
            )
        st.caption(extra_text)
        if resp.message:
            if resp.status == "degraded":
                st.warning(resp.message)
            else:
                st.caption(resp.message)
        if resp.route == "full_pipeline" and resp.run is not None:
            run = resp.run
            c1, c2, c3 = st.columns(3)
            c1.metric("流程状态", run.status)
            c2.metric("显式降级步骤", f"{sum(1 for s in run.stages if s.degraded)}/9")
            c3.metric("缓存命中", len(run.cache_hits))
            st.info("九步结果、证据表与报告已同步到「九步选品调研」页签，下方为 Markdown 报告。")
            st.markdown(run.report_markdown)
        elif resp.route == "tool" and resp.stage is not None:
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


def render_product_research_page(services: dict[str, Any]) -> None:
    spec = AGENT_SPECS["选品分析 Agent"]
    st.header("选品分析 Agent")
    st.write(spec["goal"])
    st.info(spec["note"])
    st.caption(
        "数据源：Amazon 搜索页（市场概览）+ 商品详情页（品牌/BSR/面包屑/五点/星级分布/Customers say 摘要）"
        "+ 搜索建议 Autocomplete（关键词）+ Google Trends（趋势）"
        "+ 1688 频道页（供应商报价）+ 内置费用规则表（利润）；原始逐条评论需登录未抓取，"
        "不绕过反爬、不编造，估算字段均逐项标注。"
    )
    tab_pipeline, tab_chat = st.tabs(["九步选品调研", "智能助手（意图识别 / 单工具 / 通用问答）"])
    with tab_pipeline:
        _render_research_pipeline_tab(services)
    with tab_chat:
        _render_research_chat_tab(services)


def main() -> None:
    st.set_page_config(page_title="跨境电商 Agent 平台", layout="wide")
    services = get_services()
    settings = services["settings"]

    with st.sidebar:
        st.title("跨境电商 Agent 平台")
        st.caption("5 Agent 首期 · 智能供应链 / 选品分析 / 财务对账已上线（写侧不启用）")
        pages = [SYSTEM_PAGE, RULES_PAGE, *AGENT_SPECS.keys()]
        selected = st.radio("导航", options=pages, label_visibility="collapsed")
        st.divider()
        st.caption("关键决策人工把关 · 写侧不启用 · 缺数据即停")

    if selected == SYSTEM_PAGE:
        render_system_page(services)
    elif selected == RULES_PAGE:
        render_rules_page()
    elif selected == "智能供应链 Agent":
        render_replenishment_page(services)
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "写侧不启用"
        )
    elif selected == "选品分析 Agent":
        render_product_research_page(services)
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "写侧不启用"
        )
    elif selected == "财务对账 Agent":
        render_finance_page(services)
        st.caption(
            f"当前环境：数据目录 {settings.state_dir} · 财务口径版本 fin-caliber-2026.12 · "
            "只读分析（不写 ERP / 不发起争议 / 不改账务 / 不改退款）"
        )
    else:
        render_agent_page(selected, AGENT_SPECS[selected])
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "写侧不启用"
        )


if __name__ == "__main__":
    main()
