"""Streamlit 工作台（Phase 1 骨架）。

启动：streamlit run src/interface/streamlit_app.py
- 7 个 Agent 页面为骨架（表单与契约依赖展示，计算在 Phase 3 实现）；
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
from src.config import load_settings  # noqa: E402
from src.domain.errors import ERPAuthError, ERPTransportError  # noqa: E402
from src.logging_utils import configure_logging, scrub  # noqa: E402
from src.repositories.snapshot import SnapshotStore, TTLCache  # noqa: E402
from src.rules.golden import run_golden_selfcheck  # noqa: E402

SYSTEM_PAGE = "系统状态与接口探测"
RULES_PAGE = "规则引擎金样自检"

AGENT_SPECS: dict[str, dict[str, Any]] = {
    "自动补货 Agent": {
        "goal": "降低库存资金占用、减少缺货：做到何时补、补多少、找谁买可复算、可审计、可人工把关。",
        "note": "Phase 1 仅骨架。补货公式（FR-019）、8 类停止条件、在途抵扣、供应商评分、采购草稿与审批状态机在 Phase 2/3 实现。",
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
    return {
        "settings": settings,
        "client": client,
        "adapter": adapter,
        "erp_cache": erp_cache,
        "selection_cache": TTLCache(ttl_seconds=settings.selection_cache_ttl_seconds),
        "snapshots": SnapshotStore(),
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


def main() -> None:
    st.set_page_config(page_title="跨境电商 Agent 平台", layout="wide")
    services = get_services()
    settings = services["settings"]

    with st.sidebar:
        st.title("跨境电商 Agent 平台")
        st.caption("红框 7 Agent 首期 · Phase 2 规则与控制面（只读）")
        pages = [SYSTEM_PAGE, RULES_PAGE, *AGENT_SPECS.keys()]
        selected = st.radio("导航", options=pages, label_visibility="collapsed")
        st.divider()
        st.caption("关键决策人工把关 · 写侧不启用 · 缺数据即停")

    if selected == SYSTEM_PAGE:
        render_system_page(services)
    elif selected == RULES_PAGE:
        render_rules_page()
    else:
        render_agent_page(selected, AGENT_SPECS[selected])
        st.caption(
            f"当前环境：站点默认 {settings.default_site} · 目标利润率 {settings.default_target_margin_pct}% · "
            "写侧不启用"
        )


if __name__ == "__main__":
    main()
