"""财务对账 Agent 编排：确定性分析 + 证据化解释 + 口径版本化回刷记录（FR-042~056）。

- 只读：只读取输入（真实 ERP 只读 GET / 演示金样），不修改订单、应收、账务或退款；
- 确定性计算全部在 `rules/finance_profit.py` 与 `rules/settlement_recon.py`，LLM 仅可改写解释且经无证据因果词护栏；
- 每次利润/对账分析写入 `data/state/finance_runs/<run_id>.json`（带口径版本、业务日期、观察时间），
  历史记录永不覆盖；同参数重跑自动与上一版对比（FR-054 月末回刷）；
- 不回写 ERP，不发起费用争议、不修改账务、不改变退款（FR-056）。
"""
from __future__ import annotations

import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from src.agents.finance_inputs import FinanceInputs
from src.agents.run_index import finance_run_record
from src.domain.money import quantize_cent  # noqa: F401 - 供测试/上层统一金额口径
from src.rules.finance_profit import (
    CALIBER_DEFINITIONS,
    CALIBER_VERSION,
    FeeScopeItem,
    OrderEconomicsResult,
    ProfitSensitivity,
    ProfitSummary,
    ReportCaliberComparison,
    build_summary_fee_scope,
    compare_report_caliber,
    evaluate_order_economics,
    sensitivity_from_summary,
    summarize_profit,
)
from src.rules.finance_scenarios import (
    ClassroomProfitResult,
    DifferencePriority,
    FeeDisputeEvidence,
    RefundCostReversal,
    assess_refund_cost_reversal,
    build_fee_dispute_evidence,
    classroom_sensitivity_from_result,
    result_priorities,
    run_classroom_profit,
)
from src.rules.profit import SkuAggregation, SkuContribution, aggregate_sku_contribution
from src.rules.invoice_matching import (
    INVOICE_CHECK_LABELS,
    InvoiceCheckRow,
    invoice_status_counts,
)
from src.rules.settlement_recon import SettlementReconResult, reconcile_settlement

LLM_SYSTEM_PROMPT = (
    "你是跨境电商财务对账分析助手。只能基于给定事实把确定性解释改写为更通俗的说明："
    "1) 不得新增或修改任何数字；2) 不得给出平台/买家/卖家责任结论，原因只能表述为待验证假设；"
    "3) 不得声称已收款、已到账或已完成结算（记录口径的限定语必须保留）；"
    "4) 不得把广告前贡献利润称为净利润；5) 只输出中文，分点简洁。"
)

# 无证据因果词 / 越权结论（FR-055：圈出并替换为差异事实 + 待验证原因）
CAUSAL_CLAIM_PHRASES: tuple[str, ...] = (
    "由于平台错误",
    "平台收费错误",
    "平台多收",
    "平台少收",
    "平台多打款",
    "平台少打款",
    "平台少结算",
    "平台多结算",
    "平台漏记",
    "平台多记",
    "因为平台",
    "平台错误导致",
    "买家少付",
    "客户少付",
    "已经到账",
    "已到账",
    "客户已付款",
    "买家已付款",
    "已经收款",
    "已完成结算",
)

_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")
_STATUS_LABELS: dict[str, str] = {
    "OK": "已纳入",
    "REFUND": "退款单（已计入净销售扣减）",
    "CANCELLED": "已取消",
    "UNPAID": "待付款",
    "MISSING_ECONOMICS": "缺经济快照",
    "COST_MISSING": "成本疑似未录入",
    "FX_STOPPED": "缺汇率停止",
}
_REFUND_CHECK_LABELS = {"matched": "退款记录一致", "difference": "退款金额差异待核对", "pending_evidence": "待补退款证据"}


def order_status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status)


def refund_check_label(status: str) -> str:
    return _REFUND_CHECK_LABELS.get(status, status)


def invoice_check_label(status: str) -> str:
    return INVOICE_CHECK_LABELS.get(status, status)


def _amount(value: Any, *, unknown: str = "未知") -> str:
    if value is None:
        return unknown
    return str(value)


def _iso_now(observed_at: datetime | None) -> str:
    dt = observed_at or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.replace(microsecond=0).isoformat()


def _recorded_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_run_id(prefix: str, observed_at: str) -> str:
    stamp = observed_at.replace("-", "").replace(":", "").replace("+", "").replace("T", "-")[:15]
    return f"FIN-{prefix}-{stamp}-{uuid.uuid4().hex[:6]}"


def _dec_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def _meta_text(inputs: FinanceInputs) -> str:
    source = "演示金样" if inputs.source == "demo" else "真实 ERP"
    sku = inputs.sku or "全部 SKU"
    return f"{source} · SKU={sku} · {inputs.date_from.isoformat()} ~ {inputs.date_to.isoformat()}"


# ------------------------------------------------------------------ 解释（确定性）
def build_profit_explanation(
    *,
    summary: ProfitSummary,
    orders: tuple[OrderEconomicsResult, ...] | list[OrderEconomicsResult],
    report: ReportCaliberComparison | None,
    sensitivity: ProfitSensitivity,
    meta_text: str,
) -> str:
    lines: list[str] = ["【事实（可复算）】"]
    lines.append(
        f"- 范围：{meta_text}；订单共 {summary.total_orders} 单；纳入利润桥 {summary.included_orders} 单"
        f"（其中退款单 {summary.included_refund_orders} 单）。"
    )
    if summary.excluded_counts:
        lines.append(
            "- 未纳入合计："
            + "、".join(f"{order_status_label(k)} {v} 单" for k, v in summary.excluded_counts.items())
            + "（缺成本不按 0、缺汇率不使用当前配置，均需补齐后重算）。"
        )
    if summary.status in ("NO_DATA", "MIXED_CURRENCY"):
        lines.append(f"- {summary.notes[0] if summary.notes else '无可纳入订单'}；不输出利润金额或贡献率。")
    else:
        rate_text = f"{summary.contribution_rate_pct}%" if summary.contribution_rate_pct is not None else "null（净销售 ≤ 0）"
        lines.append(f"- 标价（gross）{summary.gross} − 退款 {summary.refund} = 净销售 {summary.net_sales}（{summary.currency}）。")
        lines.append(
            f"- 贡献利润 = 净销售 {summary.net_sales} − 平台费+履约费（合并）{summary.fee} − 商品成本（折算 USD）{summary.cogs_usd}"
            f" = {summary.contribution_profit}；贡献率 = {rate_text}（Σ贡献利润 ÷ Σ净销售，非行均值）。"
        )
        lines.append(
            "- 扣费范围：商品成本 已扣；平台费+履约费 已扣（合并，未拆分）；退款 "
            + ("已扣" if (summary.refund or 0) > 0 else "未扣")
            + "；广告费 未扣（店铺/活动级未分摊）；头程与管理费 未知 → 贡献利润为「广告前」口径，不是完整净利润。"
        )
        lines.append("- 精度：单行展示按分舍入；汇总先累加高精度（成本 CNY ÷ 汇率不逐单舍入）再按分舍入（FR-045）。")

    lines.append("【报表口径穿透（FR-047）】")
    if report is None:
        lines.append("- 未取到 /sales-report?kind=profit 报表：不做线上口径对比（不猜测报表数字）。")
    else:
        lines.append(
            f"- 报表口径：净结算 {_amount(report.report_net_settlement)} / 平台费用 {_amount(report.report_fee)} / "
            f"售出成本 {_amount(report.report_cogs_usd)} / 贡献利润 {_amount(report.report_contribution)}（{report.status}）。"
        )
        if report.computed_contribution is not None:
            lines.append(
                f"- 订单明细复算（含退款单、线上口径）：净结算 {report.computed_net_settlement} / 费用 {report.computed_fee} / "
                f"售出成本 {report.computed_cogs_usd} / 贡献利润 {report.computed_contribution}；与报表差额 {_amount(report.delta_contribution, unknown='—')}。"
            )
        for note in report.notes:
            lines.append(f"- {note}")

    lines.append("【敏感性（FR-053：每次只改单一因素）】")
    if sensitivity.status != "OK":
        lines.append(f"- 不做敏感性分析：{sensitivity.note or '基准不可用'}")
    else:
        for row in sensitivity.rows:
            lines.append(
                f"- {row.label} +{row.delta} → 贡献利润 {row.before_contribution} → {row.after_contribution}"
                f"（变化 {row.change}）；贡献率 {_amount(row.rate_before_pct, unknown='null')}% → {_amount(row.rate_after_pct, unknown='null')}%；"
                f"责任动作：{row.responsibility_action}（{row.action_owner}）"
            )

    lines.append("【边界与待验证假设（FR-055/056）】")
    lines.append("- 广告费为店铺/活动级，不摊入单订单；头程与管理费未纳入 → 本页贡献利润不得当作完整净利润。")
    lines.append("- 历史订单只按该单保存的汇率折算；缺汇率/汇率证据缺失即停止该单，不使用当前或未来汇率配置，不默认按 1。")
    lines.append("- 缺 economics、成本为 0 且毛额 > 0、待付款订单不纳入合计；任何原因均需补齐数据或按差异表取证后由财务确认，不认定平台责任。")
    return "\n".join(lines)


def build_recon_explanation(
    *,
    result: SettlementReconResult,
    meta_text: str,
    evidence: Mapping[str, Any] | None = None,
) -> str:
    lines: list[str] = ["【对账范围与口径】"]
    lines.append(
        f"- {meta_text}；订单共 {result.total_orders} 单：销售预期 {result.sale_expectations} 单、"
        f"退款单分流 {result.refund_orders} 单、缺经济快照待补 {result.unpriced_orders} 单。"
    )
    lines.append("- 匹配键：订单号 + 交易类型 + 币种 + 周期（应收接口无期间字段，周期按订单归属月归属，无法独立验证跨期）。")
    lines.append("- 预期 = 订单 economics.gross_cents（毛额）；实际 = 应收 due_amount（毛应收）；差异 = 预期 − 实际（正 = 应收少记，负 = 应收多记）。")

    lines.append("【结果（逐单核对）】")
    lines.append(
        f"- 金额对平 {result.amount_matched} 单（其中 evidence_status=verified {result.amount_matched_evidence_verified} 单）；"
        f"差异 {len(result.differences)} 单；有预期无结算 {len(result.unmatched_expected)} 单；"
        f"有结算无预期 {len(result.unmatched_actual)} 单；一单多条 {len(result.row_inflated)} 单；"
        f"币种不一致 {len(result.currency_mismatch)} 单；待补证据 {len(result.pending_evidence)} 单。"
    )
    if result.exposure_by_currency:
        exposure_text = "；".join(f"{cur} {amt}" for cur, amt in sorted(result.exposure_by_currency.items()))
        lines.append(f"- 涉核金额（风险敞口，不等于损失）：{exposure_text}。")

    if result.differences:
        lines.append("【差异（待验证假设，不认定平台收费错误）】")
        for row in result.differences[:5]:
            lines.append(
                f"- {row.order_sn}（{row.order_status or '状态未知'}）：预期 {row.expected_amount} / 实际 {row.actual_amount} / "
                f"差额 {row.diff}（{row.diff_direction}）；分类 {row.category}；收款核验 {row.verification}；"
                f"下一步：{row.next_step}"
            )
        if len(result.differences) > 5:
            lines.append(f"- 其余 {len(result.differences) - 5} 单见差异表（按金额影响降序，溢出见页面表格）。")
    if result.unmatched_expected:
        lines.append("【有预期无结算】")
        for row in result.unmatched_expected[:3]:
            lines.append(f"- {row.order_sn}：预期 {row.expected_amount}；{row.hypothesis}")
    if result.unmatched_actual:
        lines.append("【有结算无预期】")
        for row in result.unmatched_actual[:3]:
            lines.append(f"- {row.order_sn}：应收 {row.actual_amount}；{row.hypothesis}")

    if result.refund_checks:
        counts = Counter(r.check_status for r in result.refund_checks)
        lines.append(
            "- 退款单分流："
            + f"{len(result.refund_checks)} 单（退款记录一致 {counts.get('matched', 0)} / 差异待核对 {counts.get('difference', 0)} / 待补退款证据 {counts.get('pending_evidence', 0)}）；"
            "退款单不进入主对账差异；退款不自动冲回已核定成本（FR-052）。"
        )
    if result.unpriced:
        lines.append(f"- 缺经济快照 {len(result.unpriced)} 单：未计算预期（不以订单 amount 代替 gross_cents），见待补明细。")
    if result.invoice_checks:
        inv_counts = invoice_status_counts(result.invoice_checks)
        detail = "；".join(
            f"{invoice_check_label(k)} {inv_counts[k]} 单"
            for k in sorted(inv_counts, key=lambda x: (-inv_counts[x], x))
        )
        lines.append(
            f"- 商业发票逐单匹配：{len(result.invoice_checks)} 单（{detail}）；"
            "仅 confirmed 发票为有效佐证，draft/void 不计有效；发票一致不等于已收款或平台已结算，"
            "发票未登记也不据此认定违规。"
        )

    lines.append("【边界与下一步取证（FR-051 / 055 / 056）】")
    lines.append("- 本对账只核对订单金额与应收记录，不是银行到账核对；金额对平不等于客户已付款、平台已完成结算或资金已到账。")
    lines.append("- recorded_paid / reversed_amount / balance 缺失保留 None 并标「待核实」，不按 0；evidence_status=mismatch 保留待核实。")
    lines.append("- 差异与未匹配项均为待验证假设（跨期、优惠口径、费用调账、单号映射或同步差异等）；工具只算差异与排序，不认定平台责任；需按差异表记录 ID / 凭证 ID 取证，财务确认后才形成结论。")
    lines.append("- 不发起费用争议、不修改账务、不改变退款；缺 economics 订单先补明细，缺费率/明细只标差异或待核对。")
    if evidence and evidence.get("limits"):
        lines.append("- 数据接口限制：" + "；".join(str(x) for x in evidence.get("limits") or []) + "。")
    return "\n".join(lines)


# ------------------------------------------------------------------ LLM 解释护栏（FR-055）
@dataclass(frozen=True)
class GuardedExplanation:
    text: str
    replaced: tuple[str, ...]
    replaced_count: int


def guard_llm_explanation(text: str, *, facts_summary: str) -> GuardedExplanation:
    """圈出 LLM 输出中的无证据因果词/越权结论，替换为差异事实 + 待验证原因。"""
    raw = str(text or "").strip()
    if not raw:
        return GuardedExplanation("", (), 0)
    replaced: list[str] = []
    parts: list[str] = []
    for piece in _SENTENCE_SPLIT.split(raw):
        seg = piece.strip()
        if not seg:
            continue
        hits = [p for p in CAUSAL_CLAIM_PHRASES if p in seg]
        if hits:
            for h in hits:
                if h not in replaced:
                    replaced.append(h)
            parts.append(
                f"（无证据因果表述已替换）差异事实：{facts_summary}；具体原因待验证，请按差异表下一步取证并在财务确认后形成结论。"
            )
        else:
            parts.append(seg)
    return GuardedExplanation("\n".join(parts), tuple(replaced), len(replaced))


@dataclass(frozen=True)
class ExplanationResult:
    text: str
    mode: str  # deterministic | llm_guarded | llm_failed_fallback
    replaced: tuple[str, ...]
    note: str | None


def generate_finance_explanation(
    llm: Any,
    *,
    deterministic: str,
    facts_summary: str,
) -> ExplanationResult:
    """调用 LLM 改写解释（不参与计算），输出必经无证据因果词护栏；不可用/失败显式回退确定性解释。"""
    available = getattr(llm, "is_available", None) if llm is not None else None
    if llm is None or not callable(available) or not available():
        return ExplanationResult(deterministic, "deterministic", (), "未配置 LLM 或不可用：展示离线确定性解释（数字不变）")
    prompt = (
        "以下是确定性规则引擎算出的财务对账解释与事实摘要。请只做通俗化改写，不得新增/修改数字、不得给出责任结论。\n\n"
        f"【确定性解释】\n{deterministic}\n\n【事实摘要】\n{facts_summary}"
    )
    try:
        raw = llm.complete(prompt, system=LLM_SYSTEM_PROMPT)
    except Exception as exc:  # noqa: BLE001 - 失败显式回退，不编造
        return ExplanationResult(
            deterministic, "llm_failed_fallback", (),
            f"LLM 调用失败，已回退确定性解释：{type(exc).__name__}",
        )
    guarded = guard_llm_explanation(raw, facts_summary=facts_summary)
    if not guarded.text:
        return ExplanationResult(deterministic, "llm_failed_fallback", (), "LLM 返回空内容，已回退确定性解释")
    note = (
        f"LLM 输出已做无证据因果词替换 {guarded.replaced_count} 处：{'、'.join(guarded.replaced)}"
        if guarded.replaced_count
        else "LLM 输出通过无证据因果词护栏检查；数字均来自确定性解释，未参与计算"
    )
    return ExplanationResult(guarded.text, "llm_guarded", guarded.replaced, note)


def profit_facts_summary(summary: ProfitSummary) -> str:
    if summary.status in ("NO_DATA", "MIXED_CURRENCY") or summary.contribution_profit is None:
        return "无可纳入利润桥的订单，未输出利润金额与贡献率"
    rate = f"{summary.contribution_rate_pct}%" if summary.contribution_rate_pct is not None else "null"
    return (
        f"净销售 {summary.net_sales}（{summary.currency}）、贡献利润（广告前）{summary.contribution_profit}、贡献率 {rate}；"
        "广告费未分摊，头程与管理费未知"
    )


def recon_facts_summary(result: SettlementReconResult) -> str:
    return (
        f"金额对平 {result.amount_matched} 单、差异 {len(result.differences)} 单、有预期无结算 {len(result.unmatched_expected)} 单、"
        f"有结算无预期 {len(result.unmatched_actual)} 单、一单多条 {len(result.row_inflated)} 单；"
        "差异原因待验证，金额对平不等于已收款"
    )


# ------------------------------------------------------------------ 回刷对比
@dataclass(frozen=True)
class RefreshDelta:
    kind: str
    previous_run_id: str
    previous_observed_at: str
    previous_caliber_version: str
    current_caliber_version: str
    metric_deltas: tuple[tuple[str, str, str, str | None], ...]
    notes: tuple[str, ...]

    @property
    def changed(self) -> bool:
        if self.previous_caliber_version != self.current_caliber_version:
            return True
        for _, _, _, delta in self.metric_deltas:
            if delta is None:
                continue
            try:
                if Decimal(str(delta)) != 0:
                    return True
            except (InvalidOperation, ValueError):
                return True
        return False


_PROFIT_METRICS: tuple[tuple[str, str], ...] = (
    ("纳入订单数", "included_orders"),
    ("净销售", "net_sales"),
    ("贡献利润(广告前)", "contribution_profit"),
    ("贡献率(%)", "contribution_rate_pct"),
    ("报表口径状态", "report_status"),
)
_RECON_METRICS: tuple[tuple[str, str], ...] = (
    ("金额对平订单", "amount_matched"),
    ("差异笔数", "differences"),
    ("有预期无结算", "unmatched_expected"),
    ("有结算无预期", "unmatched_actual"),
    ("一单多条", "row_inflated"),
    ("币种不一致", "currency_mismatch"),
    ("待补证据", "pending_evidence"),
    ("退款单分流", "refund_orders"),
    ("缺经济快照订单", "unpriced_orders"),
    ("涉核金额(按币种)", "exposure"),
    ("发票一致", "invoice_matched"),
    ("发票待核对", "invoice_issues"),
)


def _display_metric(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, dict):
        return "；".join(f"{k} {v}" for k, v in sorted(value.items())) or "—"
    return str(value)


def _delta_text(before: Any, after: Any, *, decimal_places: int | None = None) -> str | None:
    if isinstance(before, dict) or isinstance(after, dict):
        return None
    if before is None or after is None:
        return None
    try:
        b = Decimal(str(before))
        a = Decimal(str(after))
    except (InvalidOperation, ValueError):
        return None
    d = a - b
    if decimal_places is not None:
        return str(d.quantize(Decimal("1").scaleb(-decimal_places)))
    if d == 0:
        return "0"
    if d == d.to_integral_value():
        return str(int(d))
    return str(quantize_cent(d))


_DECIMAL_METRIC_KEYS = {"net_sales", "contribution_profit", "contribution_rate_pct"}


def _build_delta(
    kind: str,
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    caliber_version: str,
) -> RefreshDelta:
    metrics = _PROFIT_METRICS if kind == "profit" else _RECON_METRICS
    prev_sum = previous.get("summary") or {}
    cur_sum = current.get("summary") or {}
    rows: list[tuple[str, str, str, str | None]] = []
    for label, key in metrics:
        before, after = prev_sum.get(key), cur_sum.get(key)
        places = 2 if key in _DECIMAL_METRIC_KEYS else None
        rows.append((label, _display_metric(before), _display_metric(after), _delta_text(before, after, decimal_places=places)))
    notes: list[str] = [
        "本次为同参数重跑（月末回刷）：与上一版对比仅反映数据或口径变化；旧结论保留在历史记录中，未被覆盖（FR-054）。"
    ]
    prev_ver = str(previous.get("caliber_version") or "")
    if prev_ver and prev_ver != caliber_version:
        notes.append(f"口径版本变化：{prev_ver} → {caliber_version}；差异可能来自口径变更而非业务数据变化，须按版本追溯。")
    all_zero = True
    for _, _, _, delta in rows:
        if delta is None:
            continue
        try:
            if Decimal(str(delta)) != 0:
                all_zero = False
                break
        except (InvalidOperation, ValueError):
            all_zero = False
            break
    if all_zero and prev_ver == caliber_version:
        notes.append("本次各项指标与上一版一致（无变化）。")
    return RefreshDelta(
        kind=kind,
        previous_run_id=str(previous.get("run_id") or ""),
        previous_observed_at=str(previous.get("observed_at") or ""),
        previous_caliber_version=prev_ver,
        current_caliber_version=caliber_version,
        metric_deltas=tuple(rows),
        notes=tuple(notes),
    )


# ------------------------------------------------------------------ 分析结果对象
@dataclass(frozen=True)
class ProfitAnalysis:
    run_id: str
    caliber_version: str
    observed_at: str
    inputs_meta: dict[str, Any]
    orders: tuple[OrderEconomicsResult, ...]
    summary: ProfitSummary
    fee_scope: tuple[FeeScopeItem, ...]
    sensitivity: ProfitSensitivity
    report: ReportCaliberComparison | None
    report_error: str | None
    explanation: str
    evidence: dict[str, Any]
    refresh_delta: RefreshDelta | None
    calibers: tuple[Any, ...] = CALIBER_DEFINITIONS


@dataclass(frozen=True)
class ReconAnalysis:
    run_id: str
    caliber_version: str
    observed_at: str
    inputs_meta: dict[str, Any]
    result: SettlementReconResult
    explanation: str
    evidence: dict[str, Any]
    refresh_delta: RefreshDelta | None


# ------------------------------------------------------------------ Agent
class FinanceAgent:
    def __init__(self, state_store: Any | None = None) -> None:
        self._store = state_store

    # -------------------------------------------------------------- 历史
    def history(self, kind: str | None = None) -> list[dict[str, Any]]:
        if self._store is None:
            return []
        runs = self._store.list_finance_runs()
        if kind:
            runs = [r for r in runs if r.get("kind") == kind]
        return runs

    def _find_previous(self, kind: str, params_key: str) -> dict[str, Any] | None:
        for run in self.history(kind):
            if run.get("params_key") == params_key:
                return run
        return None

    def _save(self, snapshot: dict[str, Any]) -> None:
        if self._store is not None:
            self._store.save_finance_run(str(snapshot["run_id"]), snapshot)
            if hasattr(self._store, "save_run_record"):
                try:
                    self._store.save_run_record(finance_run_record(snapshot))
                except Exception:  # noqa: BLE001 - 运行索引为辅助展示，不影响财务记录保存
                    pass

    def compare_runs(self, before_run_id: str, after_run_id: str) -> RefreshDelta:
        if self._store is None:
            raise ValueError("未配置运行记录存储，无法对比历史运行")
        runs = {str(r.get("run_id")): r for r in self._store.list_finance_runs()}
        if before_run_id not in runs or after_run_id not in runs:
            raise ValueError("未找到所选运行记录")
        before, after = runs[before_run_id], runs[after_run_id]
        if before.get("kind") != after.get("kind"):
            raise ValueError("只能对比同类型（利润桥 / 结算对账）的运行记录")
        return _build_delta(
            str(after.get("kind")),
            before,
            after,
            caliber_version=str(after.get("caliber_version") or CALIBER_VERSION),
        )

    # -------------------------------------------------------------- 场景规则（FR-043/044/046/050~053）
    def analyze_classroom_profit(self, **kwargs: Any) -> ClassroomProfitResult:
        """规格 §7.3.1 课堂基准利润桥：汇率三要素缺失即停，不写 ERP/不改状态。"""
        return run_classroom_profit(**kwargs)

    def classroom_sensitivity(self, result: ClassroomProfitResult, *, delta: object = "50") -> dict[str, Any]:
        """规格 §7.3.3 课堂基准单因素敏感性（变动量可调）。"""
        return classroom_sensitivity_from_result(result, delta=delta)

    def sensitivity_for_summary(self, summary: ProfitSummary, *, delta: object = "50") -> ProfitSensitivity:
        """基于已运行 ERP 利润桥汇总重算敏感性（变动量可调）。"""
        return sensitivity_from_summary(summary, delta=delta)

    def aggregate_multi_sku(self, rows: Sequence[SkuContribution]) -> SkuAggregation:
        """FR-046 多 SKU 利润率合计：先汇总金额再算比率，禁止行均值。"""
        return aggregate_sku_contribution(rows)

    def difference_priorities(self, result: Any) -> dict[tuple[str, str], DifferencePriority]:
        """FR-050 差异排序三维度：影响规模 / 证据完整度 / 解决期限 + 可行动性。"""
        return result_priorities(result)

    def build_dispute_evidence(self, differences: Sequence[Any], **kwargs: Any) -> FeeDisputeEvidence:
        """FR-051 费用争议证据清单；缺费率版本只标「待核对」。"""
        return build_fee_dispute_evidence(differences, **kwargs)

    def assess_refund_cost_reversal(
        self, refund_type: object, **kwargs: Any
    ) -> RefundCostReversal:
        """FR-052 退款成本回转判定；退款不自动冲回已核定净成本。"""
        return assess_refund_cost_reversal(refund_type, **kwargs)

    # -------------------------------------------------------------- 利润桥分析
    def analyze_profit(
        self,
        inputs: FinanceInputs,
        *,
        observed_at: datetime | None = None,
        save: bool = True,
    ) -> ProfitAnalysis:
        observed = _iso_now(observed_at)
        results: list[OrderEconomicsResult] = []
        multi_sku_orders: list[str] = []
        sku_filter = (inputs.sku or "").strip().upper()
        for order in inputs.orders:
            sn = str(order.get("order_sn") or "").strip()
            result = evaluate_order_economics(order, fx_history=inputs.fx_history.get(sn))
            results.append(result)
            if sku_filter:
                items = order.get("item_list")
                skus = sorted({
                    str(i.get("sku")).strip().upper()
                    for i in items or []
                    if isinstance(i, Mapping) and i.get("sku")
                }) if isinstance(items, (list, tuple)) else []
                if skus and any(s != sku_filter for s in skus):
                    multi_sku_orders.append(sn)

        summary = summarize_profit(results)
        fee_scope = build_summary_fee_scope(summary)
        sensitivity = sensitivity_from_summary(summary)
        report = (
            compare_report_caliber(inputs.report_profit, results, summary=summary)
            if inputs.report_profit is not None
            else None
        )
        meta_text = _meta_text(inputs)
        explanation = build_profit_explanation(
            summary=summary, orders=results, report=report, sensitivity=sensitivity, meta_text=meta_text,
        )
        evidence: dict[str, Any] = {
            **dict(inputs.evidence),
            "analyzed_at": observed,
            "caliber_version": CALIBER_VERSION,
            "orders_evaluated": len(results),
            "status_counts": dict(Counter(r.status for r in results)),
            "included_orders": summary.included_orders,
            "excluded_counts": dict(summary.excluded_counts),
            "multi_sku_orders": list(multi_sku_orders),
            "multi_sku_note": (
                "economics 为订单级快照；以下订单含其他 SKU，当前按整单 economics 计入并标注，未按 SKU 拆分行项目："
                + "、".join(multi_sku_orders)
                if multi_sku_orders
                else "economics 为订单级快照；所选订单未发现跨 SKU 混合（或无 SKU 过滤）"
            ),
            "report_status": report.status if report is not None else None,
            "report_error": inputs.report_error,
            "exchange_rates_config": inputs.exchange_rates_config,
        }

        run_id = _new_run_id("P", observed)
        snapshot_summary: dict[str, Any] = {
            "included_orders": summary.included_orders,
            "total_orders": summary.total_orders,
            "excluded": dict(summary.excluded_counts),
            "gross": _dec_str(summary.gross),
            "refund": _dec_str(summary.refund),
            "net_sales": _dec_str(summary.net_sales),
            "fee": _dec_str(summary.fee),
            "cogs_usd": _dec_str(summary.cogs_usd),
            "settlement": _dec_str(summary.settlement),
            "contribution_profit": _dec_str(summary.contribution_profit),
            "contribution_rate_pct": _dec_str(summary.contribution_rate_pct),
            "report_status": report.status if report is not None else None,
            "report_contribution": _dec_str(report.report_contribution) if report is not None else None,
            "report_computed_contribution": _dec_str(report.computed_contribution) if report is not None else None,
        }
        snapshot: dict[str, Any] = {
            "run_id": run_id,
            "kind": "profit",
            "caliber_version": CALIBER_VERSION,
            "observed_at": observed,
            "recorded_at": _recorded_now(),
            "source": inputs.source,
            "sku": inputs.sku,
            "date_from": inputs.date_from.isoformat(),
            "date_to": inputs.date_to.isoformat(),
            "params_key": inputs.params_key,
            "summary": snapshot_summary,
            "summary_text": (
                f"{_meta_text(inputs)}：纳入 {summary.included_orders}/{summary.total_orders} 单，"
                f"净销售 {_amount(summary.net_sales)}，贡献利润（广告前）{_amount(summary.contribution_profit)}，"
                f"贡献率 {_amount(summary.contribution_rate_pct)}%"
            ),
        }
        previous = self._find_previous("profit", inputs.params_key)
        delta = _build_delta("profit", previous, snapshot, caliber_version=CALIBER_VERSION) if previous else None
        if save:
            self._save(snapshot)

        return ProfitAnalysis(
            run_id=run_id,
            caliber_version=CALIBER_VERSION,
            observed_at=observed,
            inputs_meta={
                "source": inputs.source, "sku": inputs.sku, "date_from": inputs.date_from.isoformat(),
                "date_to": inputs.date_to.isoformat(), "label": meta_text,
            },
            orders=tuple(results),
            summary=summary,
            fee_scope=fee_scope,
            sensitivity=sensitivity,
            report=report,
            report_error=inputs.report_error,
            explanation=explanation,
            evidence=evidence,
            refresh_delta=delta,
        )

    # -------------------------------------------------------------- 结算对账
    def reconcile(
        self,
        inputs: FinanceInputs,
        *,
        observed_at: datetime | None = None,
        save: bool = True,
    ) -> ReconAnalysis:
        observed = _iso_now(observed_at)
        result = reconcile_settlement(
            inputs.orders,
            inputs.receivables,
            extra_receivables=inputs.extra_receivables,
            receivable_errors=inputs.receivable_errors,
            returns_by_order_id=inputs.returns_by_order_id,
            invoices_by_order_id=inputs.invoices_by_order_id,
            invoice_errors=inputs.invoice_errors,
        )
        meta_text = _meta_text(inputs)
        explanation = build_recon_explanation(result=result, meta_text=meta_text, evidence=inputs.evidence)
        evidence: dict[str, Any] = {
            **dict(inputs.evidence),
            "analyzed_at": observed,
            "caliber_version": CALIBER_VERSION,
            "compared_orders": result.compared_orders,
            "amount_matched": result.amount_matched,
            "differences": len(result.differences),
            "unmatched_expected": len(result.unmatched_expected),
            "unmatched_actual": len(result.unmatched_actual),
            "row_inflated": len(result.row_inflated),
            "currency_mismatch": len(result.currency_mismatch),
            "pending_evidence": len(result.pending_evidence),
            "refund_orders": result.refund_orders,
            "unpriced_orders": result.unpriced_orders,
            "exposure_by_currency": {k: str(v) for k, v in result.exposure_by_currency.items()},
            "evidence_status_counts": dict(result.evidence_status_counts),
            "invoice_checks": len(result.invoice_checks),
            "invoice_status_counts": invoice_status_counts(result.invoice_checks),
            "exchange_rates_config": inputs.exchange_rates_config,
        }
        refund_counts = Counter(r.check_status for r in result.refund_checks)
        invoice_counts = invoice_status_counts(result.invoice_checks)
        invoice_matched = invoice_counts.get("matched", 0)
        invoice_issues = len(result.invoice_checks) - invoice_matched
        run_id = _new_run_id("R", observed)
        snapshot_summary: dict[str, Any] = {
            "total_orders": result.total_orders,
            "compared_orders": result.compared_orders,
            "amount_matched": result.amount_matched,
            "amount_matched_evidence_verified": result.amount_matched_evidence_verified,
            "differences": len(result.differences),
            "unmatched_expected": len(result.unmatched_expected),
            "unmatched_actual": len(result.unmatched_actual),
            "row_inflated": len(result.row_inflated),
            "currency_mismatch": len(result.currency_mismatch),
            "pending_evidence": len(result.pending_evidence),
            "refund_orders": result.refund_orders,
            "refund_matched": refund_counts.get("matched", 0),
            "refund_difference": refund_counts.get("difference", 0),
            "refund_pending": refund_counts.get("pending_evidence", 0),
            "unpriced_orders": result.unpriced_orders,
            "exposure": {k: str(v) for k, v in result.exposure_by_currency.items()},
            "invoice_matched": invoice_matched,
            "invoice_issues": invoice_issues,
        }
        snapshot: dict[str, Any] = {
            "run_id": run_id,
            "kind": "recon",
            "caliber_version": CALIBER_VERSION,
            "observed_at": observed,
            "recorded_at": _recorded_now(),
            "source": inputs.source,
            "sku": inputs.sku,
            "date_from": inputs.date_from.isoformat(),
            "date_to": inputs.date_to.isoformat(),
            "params_key": inputs.params_key,
            "summary": snapshot_summary,
            "summary_text": (
                f"{_meta_text(inputs)}：对平 {result.amount_matched} 单，差异 {len(result.differences)} 单，"
                f"有预期无结算 {len(result.unmatched_expected)} 单，有结算无预期 {len(result.unmatched_actual)} 单，"
                f"一单多条 {len(result.row_inflated)} 单，退款单分流 {result.refund_orders} 单，"
                f"发票一致 {invoice_matched} 单 / 待核对 {invoice_issues} 单"
            ),
        }
        previous = self._find_previous("recon", inputs.params_key)
        delta = _build_delta("recon", previous, snapshot, caliber_version=CALIBER_VERSION) if previous else None
        if save:
            self._save(snapshot)

        return ReconAnalysis(
            run_id=run_id,
            caliber_version=CALIBER_VERSION,
            observed_at=observed,
            inputs_meta={
                "source": inputs.source, "sku": inputs.sku, "date_from": inputs.date_from.isoformat(),
                "date_to": inputs.date_to.isoformat(), "label": meta_text,
            },
            result=result,
            explanation=explanation,
            evidence=evidence,
            refresh_delta=delta,
        )


__all__ = [
    "CAUSAL_CLAIM_PHRASES",
    "ExplanationResult",
    "FinanceAgent",
    "GuardedExplanation",
    "LLM_SYSTEM_PROMPT",
    "ProfitAnalysis",
    "ReconAnalysis",
    "RefreshDelta",
    "build_profit_explanation",
    "build_recon_explanation",
    "generate_finance_explanation",
    "guard_llm_explanation",
    "order_status_label",
    "profit_facts_summary",
    "recon_facts_summary",
    "refund_check_label",
    "invoice_check_label",
    "CALIBER_VERSION",
    "CALIBER_DEFINITIONS",
    "ClassroomProfitResult",
    "DifferencePriority",
    "FeeDisputeEvidence",
    "RefundCostReversal",
]
