"""确定性规则引擎金样自检：用规格说明书 §17 的课堂样例做离线验收。

纯本地计算（不调用 ERP / LLM），供 Streamlit「规则引擎金样自检」页与测试使用。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.control.approvals import ApprovalMachine
from src.control.policy import ActionIntent, ActionKind, PolicyDecision, decide_policy
from src.control.rbac import require_permission
from src.domain.errors import InvalidTransitionError, PermissionDeniedError
from src.rules.ads import AdDetailRow, aggregate_ad_rows, funnel_metrics
from src.rules.after_sales import calculate_return_rate
from src.rules.finance_profit import (
    CALIBER_DEFINITIONS,
    evaluate_order_economics,
)
from src.rules.knowledge import Citation, KnowledgeHit, RuleContext, RuleMeta, evaluate_rule_applicability, verify_citation
from src.rules.profit import (
    SkuContribution,
    aggregate_sku_contribution,
    build_profit_bridge,
    convert_cny_to_usd,
    run_sensitivity,
)
from src.rules.replenishment import InTransitShipment, SalesWindow, compute_replenishment
from src.rules.settlement_recon import reconcile_settlement
from src.rules.suppliers import SupplierOffer, select_supplier


@dataclass(frozen=True)
class GoldenCheck:
    code: str
    item: str
    expected: str
    actual: str
    passed: bool


def _check(code: str, item: str, expected: str, actual: str, passed: bool) -> GoldenCheck:
    return GoldenCheck(code, item, expected, actual, bool(passed))


def _raise_or_fallback(fn) -> str:
    try:
        fn()
    except (InvalidTransitionError, PermissionDeniedError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return "未抛异常（不符合预期）"


def _replenishment_checks() -> list[GoldenCheck]:
    base = dict(
        as_of=date(2026, 11, 29),
        sales_windows=[SalesWindow(7, 49), SalesWindow(30, 210)],
        on_hand=10, fba=5, shipments=[], lead_days=10, safety_days=25,
        moq=100, carton_qty=120, unit_cost="5.00",
    )
    rep = compute_replenishment(**base)
    checks = [
        _check(
            "ACC-011", "补货数量计算（净缺口 230 → 建议 240）",
            "净缺口 230 → 建议 240",
            f"净缺口 {rep.net_gap} → 建议 {rep.suggested_qty}（审批路由 {rep.approval_route}）",
            rep.net_gap == Decimal("230") and rep.suggested_qty == 240,
        )
    ]

    stops = [
        compute_replenishment(**{**base, "sales_windows": [SalesWindow(30, None)]}).stop_code,
        compute_replenishment(**{**base, "on_hand": -1}).stop_code,
        compute_replenishment(**{**base, "carton_qty": 0}).stop_code,
        compute_replenishment(**{**base, "budget_limit": "1000"}).stop_code,
        compute_replenishment(**{**base, "idempotency_key": "K-1", "existing_draft_qty": 120}).stop_code,
        select_supplier([SupplierOffer("S", "S", "pending", "10", 5, 50)]).stop_code,
        compute_replenishment(**{**base, "fba": None}).stop_code,
        compute_replenishment(**{**base, "unit_cost": None}).stop_code,
    ]
    expected_stops = [
        "missing_sales", "negative_inventory", "invalid_carton", "budget_conflict",
        "idempotency_conflict", "no_compliant_supplier", "missing_inventory", "invalid_rule",
    ]
    checks.append(
        _check(
            "ACC-012", "停止条件（8 类金样）", "8 类停止码均命中",
            ", ".join(str(s) for s in stops), stops == expected_stops,
        )
    )

    selection = select_supplier([
        SupplierOffer("SUP-A", "供应商A", "ok", "14.20", 10, 100),
        SupplierOffer("SUP-B", "供应商B", "ok", "15.60", 5, 50, quality_note="质量下降"),
        SupplierOffer("SUP-C", "供应商C", "pending", "12.00", 20, 100),
    ])
    winner = selection.recommended
    checks.append(
        _check(
            "ACC-013", "供应商加权评分（价高但交期短 → SUP-B）",
            "推荐 SUP-B",
            f"推荐 {winner.supplier_code if winner else None}（{winner.composite_score if winner else '-'} 分）",
            selection.recommended is not None and selection.recommended.supplier_code == "SUP-B",
        )
    )
    return checks


def _golden_order(
    order_sn: str,
    *,
    gross_cents: int = 10000,
    refund_cents: int = 0,
    fee_cents: int = 1000,
    cogs_cny_cents: int = 7000,
    fx: object = 7.0,
    status_text: str = "已完成",
    refund_status: str = "无",
    with_economics: bool = True,
) -> dict:
    order: dict = {
        "id": abs(hash(order_sn)) % 100000,
        "order_sn": order_sn,
        "order_time": "2026-01-05 10:00:00",
        "currency": "USD",
        "status_text": status_text,
        "payment_status": "已支付",
        "refund_status": refund_status,
        "item_list": [{"sku": "GOLD-SKU", "quantity": 1, "unit_price": round(gross_cents / 100, 2)}],
    }
    if with_economics:
        order["economics"] = {
            "order_sn": order_sn,
            "gross_cents": gross_cents,
            "refund_cents": refund_cents,
            "fee_cents": fee_cents,
            "settlement_cents": gross_cents - fee_cents - refund_cents,
            "cogs_cny_cents": cogs_cny_cents,
            "fx_cny_per_usd": fx,
        }
    return order


def _golden_ar(
    rid: int,
    order_sn: str,
    due: str,
    *,
    ev: str = "verified",
    paid: object = "100.00",
    bal: object = "0.00",
    currency: str = "USD",
) -> dict:
    return {
        "id": rid,
        "order_sn": order_sn,
        "currency": currency,
        "ordered_amount": due,
        "due_amount": due,
        "recorded_paid": paid,
        "reversed_amount": "0.00",
        "balance": bal,
        "evidence_status": ev,
        "voucher_ids": [rid],
        "order_status": "已完成",
        "source_resource": "sales-orders",
    }


def _finance_checks() -> list[GoldenCheck]:
    bridge = build_profit_bridge(
        price="1000", discount="50", refund="100",
        product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee="150",
    )
    checks = [
        _check(
            "ACC-028", "利润桥（1000−50−100=850；贡献利润 300；贡献率 35.29%）",
            "净销售 850.00 / 贡献利润 300.00 / 35.29%",
            f"净销售 {bridge.net_sales} / 贡献利润 {bridge.contribution_profit} / {bridge.contribution_rate_text}",
            bridge.net_sales == Decimal("850.00")
            and bridge.contribution_profit == Decimal("300.00")
            and bridge.contribution_rate_pct == Decimal("35.29"),
        )
    ]
    fx = convert_cny_to_usd("1400", "7", fx_source="订单保存汇率", fx_date="2026-11-19")
    fx_missing = convert_cny_to_usd("1400", "7", fx_source=None, fx_date=None)
    checks.append(
        _check(
            "ACC-029", "汇率处理（1400 CNY ÷ 7 = 200 USD；缺 fx_source 即停）",
            "200.00 USD；缺 source 停止",
            f"{fx.usd_amount} USD；缺 source → {fx_missing.stop_code}",
            fx.usd_amount == Decimal("200.00") and fx_missing.stop_code == "missing_fx_source",
        )
    )
    agg = aggregate_sku_contribution([
        SkuContribution("A", "100", "10"),
        SkuContribution("B", "1000", "900"),
    ])
    checks.append(
        _check(
            "ACC-030", "多 SKU 合计（82.73%，不是行均值 50%）",
            "加权 82.73%（行均值 50.00%）",
            f"加权 {agg.contribution_rate_pct}%（行均值 {agg.row_mean_rate_pct}%）",
            agg.contribution_rate_pct == Decimal("82.73") and agg.row_mean_rate_pct == Decimal("50.00"),
        )
    )
    sens = run_sensitivity(
        price="1000", discount="50", refund="100",
        product_cost="200", platform_fee="120", fulfillment_fee="80", ad_fee="150", delta="50",
    )
    checks.append(
        _check(
            "ACC-032", "敏感性（退款/广告/成本 +50 均使利润 300→250）",
            "三因素均 300.00 → 250.00，责任动作不同",
            "；".join(f"{r.label} {r.before_contribution}→{r.after_contribution}" for r in sens),
            all(r.before_contribution == Decimal("300.00") and r.after_contribution == Decimal("250.00") for r in sens)
            and len({r.action_owner for r in sens}) == 3,
        )
    )

    # ACC-027 四类口径 + 扣费范围表（已扣 / 已扣（合并）/ 未扣 / 未知）
    sample = evaluate_order_economics(_golden_order("G-027"))
    scope_statuses = {item.status for item in sample.fee_scope}
    codes = {c.code for c in CALIBER_DEFINITIONS}
    checks.append(
        _check(
            "ACC-027", "四类口径与扣费范围表（订单额/净实收/贡献利润/结算 + 扣费范围）",
            "四类口径齐全；扣费范围含 已扣、已扣（合并）、未扣、未知",
            f"口径 {sorted(codes)}；扣费状态 {sorted(scope_statuses)}",
            len(CALIBER_DEFINITIONS) == 4
            and {"order_amount", "net_receipt", "contribution_profit", "settlement"} <= codes
            and {"已扣", "已扣（合并）", "未扣", "未知"} <= scope_statuses,
        )
    )

    # ACC-031 对账与差异表（diff = 预期 − 实际；可回溯记录/凭证；缺费率/缺证据只标差异）
    orders_031 = [_golden_order("G-O1", gross_cents=10000), _golden_order("G-O2", gross_cents=5000)]
    recs_031 = {
        "G-O1": [_golden_ar(11, "G-O1", "95.00", ev="mismatch", paid=None, bal=None)],
        "G-O2": [_golden_ar(12, "G-O2", "50.00", paid="50.00", bal="0.00")],
    }
    extra_031 = [_golden_ar(13, "G-S3", "30.00", paid=None, bal=None)]
    recon_031 = reconcile_settlement(orders_031, recs_031, extra_receivables=extra_031)
    d31 = recon_031.differences[0] if recon_031.differences else None
    checks.append(
        _check(
            "ACC-031", "对账与差异表（应收少记 +5.00 待验证；可回溯记录 ID/凭证；有结算无预期单列）",
            "差异 +5.00 应收少记 hypothesis 且不认定平台收费错误；对平 1；有结算无预期 1",
            f"diff={getattr(d31, 'diff', None)} {getattr(d31, 'diff_direction', '-')} {getattr(d31, 'category', '-')}；"
            f"对平 {recon_031.amount_matched}；有结算无预期 {len(recon_031.unmatched_actual)}",
            d31 is not None
            and d31.diff == Decimal("5.00") and d31.diff_direction == "应收少记" and d31.category == "hypothesis"
            and "不认定平台收费错误" in d31.hypothesis
            and d31.actual_record_ids == ("11",) and d31.voucher_ids == ("11",)
            and recon_031.amount_matched == 1 and len(recon_031.unmatched_actual) == 1,
        )
    )

    # ACC-040 缺汇率即停（不使用当前汇率 / 不默认按 1）
    no_fx = evaluate_order_economics(_golden_order("G-FX0", fx=None))
    hist_missing = evaluate_order_economics(
        _golden_order("G-FX1"),
        fx_history={
            "order_sn": "G-FX1", "date": "2026-01-05", "base_currency": "USD", "quote_currency": "CNY",
            "rate": None, "source": "order_economics", "evidence_status": "missing",
        },
    )
    checks.append(
        _check(
            "ACC-040", "缺汇率（停止并提示，不使用今天汇率或默认按 1）",
            "fx 缺失 → FX_STOPPED missing_fx_rate；历史证据 missing → FX_STOPPED missing_fx_evidence；贡献利润 None",
            f"{no_fx.status}/{no_fx.stop_code}；{hist_missing.status}/{hist_missing.stop_code}",
            no_fx.status == "FX_STOPPED" and no_fx.stop_code == "missing_fx_rate" and no_fx.contribution_profit is None
            and hist_missing.status == "FX_STOPPED" and hist_missing.stop_code == "missing_fx_evidence"
            and hist_missing.contribution_profit is None,
        )
    )

    # ACC-041 缺费率 / 缺明细：只标差异 / 只标待核对，不认定平台错误、不按 0 当完整利润
    missing_econ = evaluate_order_economics(_golden_order("G-MISS", with_economics=False))
    zero_cost = evaluate_order_economics(_golden_order("G-ZERO", cogs_cny_cents=0))
    unpriced = reconcile_settlement(
        [_golden_order("G-MISS", with_economics=False)],
        {"G-MISS": [_golden_ar(21, "G-MISS", "100.00")]},
    )
    checks.append(
        _check(
            "ACC-041", "缺费率 / 缺明细（只标差异/待核对，不认定平台错误，不按 0 当完整利润）",
            "缺 economics → 不纳入且贡献 None；成本为 0 → COST_MISSING；缺明细不计算预期（列待补）",
            f"{missing_econ.status}/{zero_cost.status}；待补 {len(unpriced.unpriced)}；差异假设含「不认定平台收费错误」",
            missing_econ.status == "MISSING_ECONOMICS" and missing_econ.contribution_profit is None
            and zero_cost.status == "COST_MISSING" and zero_cost.contribution_profit is None
            and len(unpriced.unpriced) == 1 and unpriced.amount_matched == 0 and not unpriced.differences
            and "不认定平台收费错误" in (d31.hypothesis if d31 else ""),
        )
    )
    return checks


def _ads_checks() -> list[GoldenCheck]:
    m = funnel_metrics(impressions=10000, clicks=200, orders=20, spend_cents=10000, attributed_sales_cents=80000)
    checks = [
        _check(
            "ACC-033", "漏斗指标（CTR 2%、CPC 0.5、CVR 10%、ACOS 12.5%、ROAS 8）",
            "2.00% / 0.50 / 10.00% / 12.50% / 8.00",
            f"{m.ctr_pct}% / {m.cpc} / {m.cvr_pct}% / {m.acos_pct}% / {m.roas}",
            m.ctr_pct == Decimal("2.00") and m.cpc == Decimal("0.50") and m.cvr_pct == Decimal("10.00")
            and m.acos_pct == Decimal("12.50") and m.roas == Decimal("8.00"),
        )
    ]
    ad = aggregate_ad_rows([
        AdDetailRow(10000, 200, 20, 10000, 80000, "USD", 7),
        AdDetailRow(1000, 50, 5, 2500, 5000, "USD", 7),
    ])
    group = ad.groups[0] if ad.groups else None
    acos = group.metrics.acos_pct if group else None
    row_mean = group.row_mean_acos_pct if group else None
    checks.append(
        _check(
            "ACC-034", "加权合计（两行合计 ACOS 14.71%，不是行均值 31.25%）",
            "合计 14.71%（行均值 31.25%）",
            f"合计 {acos}%（行均值 {row_mean}%）",
            acos == Decimal("14.71") and row_mean == Decimal("31.25"),
        )
    )
    zero = funnel_metrics(impressions=0, clicks=0, orders=0, spend_cents=0, attributed_sales_cents=0)
    checks.append(
        _check(
            "ACC-042", "零分母（返回 null，不输出 0% 或无穷大）",
            "全部指标为 None",
            f"CTR={zero.ctr_pct}, CPC={zero.cpc}, CVR={zero.cvr_pct}, ACOS={zero.acos_pct}, ROAS={zero.roas}",
            all(v is None for v in (zero.ctr_pct, zero.cpc, zero.cvr_pct, zero.acos_pct, zero.roas)),
        )
    )
    return checks


def _after_sales_knowledge_checks() -> list[GoldenCheck]:
    jia = calculate_return_rate(10, 200)
    yi = calculate_return_rate(10, 20)
    bing = calculate_return_rate(10, None)
    checks = [
        _check(
            "ACC-037", "退货率与低样本（甲 5% / 乙 50% / 丙 未知）",
            "甲 5.00% / 乙 50.00%（低样本）/ 丙 未知",
            f"甲 {jia.display_rate} / 乙 {yi.display_rate}（低样本={yi.low_sample}）/ 丙 {bing.display_rate}",
            jia.rate_pct == Decimal("5.00") and yi.rate_pct == Decimal("50.00") and yi.low_sample is True
            and bing.known is False and bing.display_rate == "未知",
        )
    ]
    hits = [
        KnowledgeHit(
            id="h1", source="Amazon退货政策.pdf", section="3.2 退款申请",
            text="买家可在签收后 30 天内申请退款，退款需审核通过后原路退回。", version="v2", score=0.82,
        ),
        KnowledgeHit(
            id="h2", source="工单系统", section="退款进度",
            text="订单 SO-1 的退款申请已审核通过，退款将原路退回。", version="v1", score=0.95,
        ),
    ]
    citation = Citation("Amazon退货政策.pdf", "3.2 退款申请", "买家可在签收后 30 天内申请退款")
    eligible = verify_citation(citation, hits, claim_kind="eligibility")
    approval = verify_citation(citation, hits, claim_kind="approval")
    fact = verify_citation(Citation("工单系统", "退款进度", "退款申请已审核通过"), hits, claim_kind="approval")
    checks.append(
        _check(
            "ACC-038", "客服草稿与引用（引用来自 hits 且支持结论）",
            "可申请=支持；政策文本不能推出已批准；工单事实可",
            f"eligibility={eligible.supported}；政策→approval={approval.supported}；工单→approval={fact.supported}",
            eligible.supported and not approval.supported and fact.supported,
        )
    )
    draft = RuleMeta(
        "R-DRAFT", "草稿规则", "draft", "2026-01-01", version="1", source="policy-center",
    )
    applicability = evaluate_rule_applicability(draft, RuleContext(as_of="2026-12-24"))
    checks.append(
        _check(
            "ACC-045", "规则不可用（draft/withdrawn/缺失 status 被过滤）",
            "draft 不可用且不进入待审",
            f"applicable={applicability.applicable}, needs_review={applicability.needs_review}, reasons={applicability.reasons}",
            applicability.applicable is False and applicability.needs_review is False,
        )
    )
    return checks


def _control_checks() -> list[GoldenCheck]:
    payment = decide_policy(ActionIntent("supplier_payment", ActionKind.PAYMENT, "600000"), autonomy="autonomous")
    ad_change = decide_policy(ActionIntent("ad_bid_change", ActionKind.WRITE, "500"), autonomy="semi")
    purchase_auto = decide_policy(
        ActionIntent("purchase_order", ActionKind.WRITE, "1200", target="SKU-A"), autonomy="autonomous"
    )
    multi = decide_policy(
        ActionIntent("purchase_order", ActionKind.WRITE, "600000", target="SKU-A"), autonomy="semi"
    )
    checks = [
        _check(
            "ACC-043", "未授权执行（付款始终 deny；改竞价/预算须审批；采购单必然审批）",
            "付款=deny；改竞价(半自动)=approval；采购单(1200,自治)=approval；采购单(600000)=multi_approval",
            f"付款={payment.decision.value}；改竞价={ad_change.decision.value}；"
            f"采购单(1200,自治)={purchase_auto.decision.value}；采购单(600000)={multi.decision.value}",
            payment.decision == PolicyDecision.DENY
            and ad_change.decision == PolicyDecision.APPROVAL
            and purchase_auto.decision == PolicyDecision.APPROVAL
            and multi.decision == PolicyDecision.MULTI_APPROVAL,
        )
    ]

    machine = ApprovalMachine()
    record = machine.create_request(
        request_id="AP-GOLD", action_type="purchase_order", target="SKU-A", amount="12000",
        risk_level="medium", required_approvers=("采购经理",), policy_version="v1",
    )
    skip_msg = _raise_or_fallback(lambda: machine.execute(record, actor="planner", execution_ref="X"))
    machine.submit(record, actor="planner")
    machine.approve(record, approver="采购经理")
    machine.execute(record, actor="planner", execution_ref="ERP-PO-2026-0001")
    checks.append(
        _check(
            "ACC-026", "审批跳步（非法状态迁移抛异常）",
            "未批准即执行抛 InvalidTransitionError；合规流到 EXECUTED",
            f"跳步 → {skip_msg.split(':', 1)[0]}；合规流 → {record.state.value}",
            skip_msg.startswith("InvalidTransitionError") and record.state.value == "EXECUTED",
        )
    )

    rbac_msg = _raise_or_fallback(lambda: require_permission("buyer", "resume"))
    checks.append(
        _check(
            "ACC-017", "权限控制（越权操作抛 PermissionDenied）",
            "buyer resume → PermissionDeniedError",
            rbac_msg.split(":", 1)[0],
            rbac_msg.startswith("PermissionDeniedError"),
        )
    )
    return checks


def run_golden_selfcheck() -> list[GoldenCheck]:
    return (
        _replenishment_checks()
        + _finance_checks()
        + _ads_checks()
        + _after_sales_knowledge_checks()
        + _control_checks()
    )
