"""供应链 Agent 四场景页面测试（规格 §7.2 / FR-019~041）。"""
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import src.config as config_module

APP_PATH = str(Path(__file__).resolve().parents[1] / "src" / "interface" / "streamlit_app.py")
SUPPLY_PAGE = "智能供应链 Agent"


@pytest.fixture(autouse=True)
def _fresh_app_env(monkeypatch, tmp_path):
    st.cache_resource.clear()
    monkeypatch.setattr(
        config_module, "load_settings", lambda *a, **k: config_module.Settings(state_dir=tmp_path)
    )
    yield
    st.cache_resource.clear()


def _app() -> AppTest:
    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.run()
    assert not at.exception
    at.radio(key="nav-page").set_value(SUPPLY_PAGE).run()
    assert not at.exception
    return at


def _df_has(at: AppTest, text: str) -> bool:
    for df in at.dataframe:
        val = df.value
        if any(text in str(c) for c in val.columns):
            return True
        for col in val.columns:
            if val[col].astype(str).str.contains(text, regex=False).any():
                return True
    return False


SNAPSHOT_SOURCE = "本地 ERP 快照（离线）"


def _use_snapshot(at: AppTest, *keys: str) -> None:
    """测试离线：统一切到本地 ERP 快照数据源（默认快照 TEE-RD-S @ 2026-03-31）。"""
    for key in keys or ("repl-source",):
        at.radio(key=key).set_value(SNAPSHOT_SOURCE).run()
        assert not at.exception


def test_supply_tabs_follow_four_scenarios():
    at = _app()
    labels = [t.label for t in at.get("tabs")]
    assert labels == [
        "1. 补货决策",
        "2. 采购计划",
        "3. 采购执行",
        "4. 闭环恢复",
        "辅助·预测/库存/审计",
    ]
    assert any("FR-019~023" in c.value for c in at.caption)
    assert any("FR-024~026" in c.value for c in at.caption)
    assert any("FR-027~033" in c.value for c in at.caption)
    assert any("FR-034~037" in c.value for c in at.caption)


def test_scenario_1_replenishment_decision_chain_and_stop_rules():
    at = _app()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception
    metrics = {(m.label, m.value) for m in at.metric}
    assert ("状态", "PENDING_APPROVAL") in metrics
    assert ("建议补货量", "24 件") in metrics
    assert ("货值", "¥936.00") in metrics
    assert ("审批路由", "auto") in metrics
    # 决策计算链 + 停止条件 + Pipeline 步骤 + 自然语言解释
    assert _df_has(at, "净缺口") and _df_has(at, "effective_in_transit")
    assert _df_has(at, "compute_replenishment") and _df_has(at, "create_approval")
    assert any("确定性公式" in m.value for m in at.markdown)
    assert any("FR-041" in e.label for e in at.expander)
    assert any("遇阻即停" in c.value or "不擅自减量" in c.value for c in at.caption)
    assert "repl_run" in at.session_state


def test_scenario_2_procurement_plan_independent_and_no_po():
    at = _app()
    _use_snapshot(at, "plan-source")
    at.number_input(key="plan-qty").set_value(700.0).run()  # 700 × 39.78 = 27846.00 > 1 万 → approval
    at.button(key="plan-run").click().run()
    assert not at.exception
    metrics = {(m.label, m.value) for m in at.metric}
    assert ("需求数量", "700 件") in metrics
    assert ("采购货值", "¥27846.00") in metrics
    assert ("审批路由", "approval") in metrics
    assert _df_has(at, "SUP-1")
    assert _df_has(at, "价格分") and _df_has(at, "综合分")
    assert any("价格（39.78）" in m.value and "交期（25 天）" in m.value for m in at.markdown)
    # 场景 2 只出采购计划，不创建 PO / 审批单
    assert "repl_run" not in at.session_state
    plan = at.session_state["supply_plan"]
    assert plan["selection"].recommended.supplier_code == "SUP-1"
    assert str(plan["cargo_value"]) == "27846.00"
    assert plan["assessment"].route.value == "approval"


def test_scenario_2_auto_uses_decision_qty():
    at = _app()
    _use_snapshot(at, "repl-source", "plan-source")
    at.button(key="repl-run").click().run()
    at.button(key="plan-run").click().run()
    assert not at.exception
    plan = at.session_state["supply_plan"]
    assert plan["qty"] == 24
    assert "场景 1 补货建议量" in plan["qty_source"]
    assert plan["selection"].recommended.supplier_code == "SUP-1"


def test_scenario_3_execution_control_plane_approval_and_tracking():
    at = _app()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception
    # 控制面判定：审批路由与策略判定分开
    assert _df_has(at, "审批路由（FR-023）") and _df_has(at, "策略判定（FR-031）")
    assert _df_has(at, "policy_decision") or _df_has(at, "approval")
    assert any("RBA" not in c.value and "付款始终 deny" in c.value for c in at.caption)
    # 角色鉴权：planner 越权批准被拒
    at.selectbox(key="repl-approval-role").set_value("planner").run()
    at.button(key="repl-approve").click().run()
    assert any("PermissionDenied" in e.value for e in at.error)
    assert at.session_state["repl_run"].status == "PENDING_APPROVAL"
    # approver 批准 → resume 写 PO 打桩 → 到货跟踪刷新
    at.selectbox(key="repl-approval-role").set_value("approver").run()
    at.button(key="repl-approve").click().run()
    assert not at.exception
    assert at.session_state["repl_run"].status == "APPROVED"
    at.button(key="repl-resume").click().run()
    assert not at.exception
    run = at.session_state["repl_run"]
    assert run.status == "EXECUTED_LOCAL"
    assert run.purchase_order.po_no == "PO-2026-0001"
    assert run.purchase_order.write_receipt["erp_written"] is False
    assert any(b.key == "repl-refresh-tracking" for b in at.button)
    at.button(key="repl-refresh-tracking").click().run()
    assert not at.exception
    assert any("arrival_checked" in str(r["result"]) for r in at.session_state["repl_run"].ledger_records)


def test_scenario_4_closure_one_click_and_checkpoint_resume():
    at = _app()
    _use_snapshot(at)
    at.button(key="e2e-run").click().run()
    assert not at.exception
    assert _df_has(at, "1. 补货数量决策") and _df_has(at, "3. 审批状态机")
    assert _df_has(at, "检查点状态") and _df_has(at, "PENDING_APPROVAL")
    assert "repl_run" in at.session_state
    run_id = at.session_state["repl_run"].run_id
    assert at.selectbox(key="e2e-run-select").value == run_id
    # 审批未完成直接 resume 应给出可读提示，不改变运行态（FR-034 短路落检查点）
    at.button(key="e2e-resume").click().run()
    assert not at.exception
    assert at.session_state["repl_run"].status == "PENDING_APPROVAL"
    # 审批通过后从检查点续跑 → 写回打桩 + 到货跟踪
    at.button(key="repl-approve").click().run()
    assert not at.exception
    at.button(key="e2e-resume").click().run()
    assert not at.exception
    assert at.session_state["repl_run"].status == "EXECUTED_LOCAL"
    assert at.session_state["repl_run"].purchase_order.po_no == "PO-2026-0001"
    assert _df_has(at, "4. ERP 写回（本地打桩）") and _df_has(at, "5. 到货跟踪")
    at.button(key="e2e-load").click().run()
    assert not at.exception
    assert at.session_state["repl_run"].run_id == run_id


def test_supply_aux_tabs_remain_available():
    at = _app()
    _use_snapshot(at, "fc-source")
    at.button(key="fc-run").click().run()
    assert not at.exception
    assert any("4.9691" in m.value for m in at.metric)
    at.radio(key="inv-source").set_value(SNAPSHOT_SOURCE).run()
    at.button(key="inv-run").click().run()
    assert not at.exception
    assert any("158" in m.value for m in at.metric)
    assert any("6162.00" in m.value for m in at.metric)
    at.radio(key="repl-source").set_value(SNAPSHOT_SOURCE).run()
    at.button(key="repl-run").click().run()
    at.selectbox(key="audit-result").set_value("pending_approval").run()
    assert not at.exception
    assert _df_has(at, "pending_approval")


def test_data_sources_only_erp_and_snapshot_and_role_controls_explained():
    """数据源只保留真实 ERP 与本地 ERP 快照；角色/自治档收进高级选项并说明用途。"""
    at = _app()
    for key in ("repl-source", "fc-source", "inv-source", "plan-source"):
        assert list(at.radio(key=key).options) == ["真实 ERP（只读 GET）", "本地 ERP 快照（离线）"], key
    assert any(e.label.startswith("高级选项") and "运行角色 / 自治档" in e.label for e in at.expander)
    role = at.selectbox(key="repl-role")
    autonomy = at.selectbox(key="repl-autonomy")
    assert "RBAC" in role.label and list(role.options) == ["planner", "buyer", "viewer"]
    assert "策略矩阵" in autonomy.label and list(autonomy.options) == ["semi", "autonomous", "assist"]
    assert role.help and "planner" in role.help and "buyer" in role.help
    assert autonomy.help and "assist" in autonomy.help and "不可撤销" in autonomy.help

    # 自治档 assist 会拒绝写操作：运行受控停止于 policy_deny
    _use_snapshot(at)
    at.selectbox(key="repl-autonomy").set_value("assist").run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    run = at.session_state["repl_run"]
    assert run.status == "STOPPED" and run.stop_code == "policy_deny"


def test_data_sources_only_erp_and_snapshot_and_role_controls_explained():
    """数据源只保留真实 ERP 与本地 ERP 快照；角色/自治档收进高级选项并说明用途。"""
    at = _app()
    for key in ("repl-source", "fc-source", "inv-source", "plan-source"):
        assert list(at.radio(key=key).options) == ["真实 ERP（只读 GET）", "本地 ERP 快照（离线）"], key
    assert any(e.label.startswith("高级选项") and "运行角色 / 自治档" in e.label for e in at.expander)
    role = at.selectbox(key="repl-role")
    autonomy = at.selectbox(key="repl-autonomy")
    assert "RBAC" in role.label and list(role.options) == ["planner", "buyer", "viewer"]
    assert "策略矩阵" in autonomy.label and list(autonomy.options) == ["semi", "autonomous", "assist"]
    assert role.help and "planner" in role.help and "buyer" in role.help
    assert autonomy.help and "assist" in autonomy.help and "不可撤销" in autonomy.help

    # 自治档 assist 会拒绝写操作：运行受控停止于 policy_deny
    _use_snapshot(at)
    at.selectbox(key="repl-autonomy").set_value("assist").run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    run = at.session_state["repl_run"]
    assert run.status == "STOPPED" and run.stop_code == "policy_deny"


def test_idempotency_conflict_stop_shows_actionable_hint(tmp_path):
    """同幂等键已有不同数量草稿 → 受控停止，并给出可执行的解决提示（换新键重跑）。"""
    import json

    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    (drafts_dir / "DRF-PURCHASE_ORDER-LEGACY.json").write_text(json.dumps({
        "receipt_id": "DRF-PURCHASE_ORDER-LEGACY",
        "kind": "purchase_order",
        "status": "DRAFT",
        "idempotency_key": "PO-TEE-RD-S-2026-03-31",
        "payload_hash": "legacy-hash",
        "payload": {"sku": "TEE-RD-S", "as_of": "2026-03-31", "suggested_qty": 72},
        "created_at": "2026-12-25T11:42:31+00:00",
    }, ensure_ascii=False), encoding="utf-8")

    at = _app()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()  # 默认幂等键 PO-<SKU>-<观察日> 与旧草稿冲突
    assert not at.exception
    run = at.session_state["repl_run"]
    assert run.stopped and run.stop_code == "idempotency_conflict"
    assert any("已停止（idempotency_conflict" in e.value for e in at.error)
    assert any("填入新键" in c.value and "PO-TEE-RD-S-2026-03-31-V2" in c.value for c in at.caption)

    # 按提示换新幂等键重跑 → 正常进入审批
    at.text_input(key="repl-idem").set_value("PO-TEE-RD-S-2026-03-31-V2").run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    run2 = at.session_state["repl_run"]
    assert run2.status == "PENDING_APPROVAL" and not run2.stopped


def test_idempotency_conflict_stop_shows_actionable_hint(tmp_path):
    """同幂等键已有不同数量草稿 → 受控停止，并给出可执行的解决提示（换新键重跑）。"""
    import json

    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    (drafts_dir / "DRF-PURCHASE_ORDER-LEGACY.json").write_text(json.dumps({
        "receipt_id": "DRF-PURCHASE_ORDER-LEGACY",
        "kind": "purchase_order",
        "status": "DRAFT",
        "idempotency_key": "PO-TEE-RD-S-2026-03-31",
        "payload_hash": "legacy-hash",
        "payload": {"sku": "TEE-RD-S", "as_of": "2026-03-31", "suggested_qty": 72},
        "created_at": "2026-12-25T11:42:31+00:00",
    }, ensure_ascii=False), encoding="utf-8")

    at = _app()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()  # 默认幂等键 PO-<SKU>-<观察日> 与旧草稿冲突
    assert not at.exception
    run = at.session_state["repl_run"]
    assert run.stopped and run.stop_code == "idempotency_conflict"
    assert any("已停止（idempotency_conflict" in e.value for e in at.error)
    assert any("填入新键" in c.value and "PO-TEE-RD-S-2026-03-31-V2" in c.value for c in at.caption)

    # 按提示换新幂等键重跑 → 正常进入审批
    at.text_input(key="repl-idem").set_value("PO-TEE-RD-S-2026-03-31-V2").run()
    at.button(key="repl-run").click().run()
    assert not at.exception
    run2 = at.session_state["repl_run"]
    assert run2.status == "PENDING_APPROVAL" and not run2.stopped


def test_replenishment_inputs_have_help_tooltips():
    """补货决策页 SKU / 观察日 / 预算输入框右上角带 ? 提示，解释各字段含义。"""
    at = _app()
    assert not at.exception
    sku = at.text_input(key="repl-sku")
    as_of = at.date_input(key="repl-as-of")
    budget = at.number_input(key="repl-budget")
    assert sku.help and "商品 SKU" in sku.help
    assert as_of.help and "30 天窗口" in as_of.help
    assert budget.help and "预算" in budget.help and "budget_conflict" in budget.help
    # 真实 ERP 模式下的高级选项同样带 ? 提示
    at.radio(key="repl-source").set_value("真实 ERP（只读 GET）").run()
    assert not at.exception
    safety = at.number_input(key="repl-safety")
    assert safety.help and "目标库存" in safety.help and "safety_days" in safety.help
    assert at.number_input(key="inv-safety").help and "safety_days" in at.number_input(key="inv-safety").help
    # 快照模式下观察日改为只读快照自带，同样保留 ? 提示
    _use_snapshot(at)
    snap_as_of = at.date_input(key="repl-as-of-snapshot")
    assert snap_as_of.help and "快照" in snap_as_of.help


def test_replenishment_inputs_have_help_tooltips():
    """补货决策页 SKU / 观察日 / 预算输入框右上角带 ? 提示，解释各字段含义。"""
    at = _app()
    assert not at.exception
    sku = at.text_input(key="repl-sku")
    as_of = at.date_input(key="repl-as-of")
    budget = at.number_input(key="repl-budget")
    assert sku.help and "商品 SKU" in sku.help
    assert as_of.help and "30 天窗口" in as_of.help
    assert budget.help and "预算" in budget.help and "budget_conflict" in budget.help
    # 快照模式下观察日改为只读快照自带，同样保留 ? 提示
    _use_snapshot(at)
    snap_as_of = at.date_input(key="repl-as-of-snapshot")
    assert snap_as_of.help and "快照" in snap_as_of.help


def test_checkpoint_select_and_resume_role_have_help_tooltips():
    """闭环恢复页签：检查点下拉与恢复角色右上角带 ? 提示。"""
    at = _app()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception
    assert at.session_state["repl_run"].status == "PENDING_APPROVAL"
    sel = at.selectbox(key="e2e-run-select")
    role = at.selectbox(key="e2e-role")
    assert sel.help and "检查点" in sel.help and "续跑" in sel.help
    assert role.help and "RBAC" in role.help and "planner" in role.help and "buyer" in role.help


def test_checkpoint_time_displayed_in_beijing_time():
    """闭环恢复页签检查点表的时间列按北京时间展示（UTC+8）。"""
    from src.interface.supply_chain_page import _to_beijing_time

    assert _to_beijing_time("2026-12-26T06:56:12+00:00") == "2026-12-26 14:56:12"
    assert _to_beijing_time("2026-12-26T06:56:12Z") == "2026-12-26 14:56:12"
    assert _to_beijing_time("2026-12-26 06:56:12") == "2026-12-26 14:56:12"
    assert _to_beijing_time("2026-12-26T23:30:00+00:00") == "2026-12-27 07:30:00"
    assert _to_beijing_time(None) == ""

    at = _app()
    _use_snapshot(at)
    at.button(key="repl-run").click().run()
    assert not at.exception
    tables = [df.value for df in at.dataframe]
    cp_tables = [t for t in tables if "run_id" in [str(c) for c in t.columns] and "检查点状态" in [str(c) for c in t.columns]]
    assert cp_tables
    cols = [str(c) for c in cp_tables[-1].columns]
    assert "更新时间（北京时间）" in cols and "更新时间(UTC)" not in cols
    value = str(cp_tables[-1]["更新时间（北京时间）"].iloc[0])
    # 与当前 UTC 时间相差 8 小时左右（北京时间应不早于 UTC 当天）
    assert value.startswith("2026-12-26")
    # 新会话（场景 3 尚未运行）的检查点回看表同样为北京时间
    at2 = _app()
    exec_tables = [
        df.value for df in at2.dataframe
        if "审批单" in [str(c) for c in df.value.columns] and "run_id" in [str(c) for c in df.value.columns]
    ]
    assert exec_tables and "更新时间（北京时间）" in [str(c) for c in exec_tables[0].columns]
