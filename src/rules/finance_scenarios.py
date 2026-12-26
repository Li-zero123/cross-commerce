"""财务对账 Agent · 场景规则补齐（规格 §7.3 / §8.3 / §9.3）。

纯确定性计算，无外部依赖与副作用：
- 课堂利润桥与汇率证据（FR-043 / FR-044 / FR-045）：缺来源/日期/方向即停，不按 1 换算；
- 差异排序三维度元数据（FR-050）：金额影响 / 证据完整度 / 解决期限 + 可行动性，不按模型置信度；
- 费用争议证据清单与费率版本（FR-051）：缺费率版本只标「待核对」，不认定平台收费错误；
- 退款成本回转判定（FR-052）：退回可售 / 残次 / 仅退款不退货，须有检验或处置依据，不自动冲回净成本；
- 课堂对账与行膨胀演示（FR-048 / FR-049 / FR-051）：同一匹配键多次结算 / 多次退款不直接相减。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from src.domain.money import percent, quantize_cent, to_decimal
from src.rules.finance_profit import FeeScopeItem, build_classroom_fee_scope
from src.rules.profit import FX_DIRECTION, ProfitBridge, build_profit_bridge, run_sensitivity
from src.rules.settlement_recon import ReceivableRecord, reconcile_settlement

_ZERO = Decimal("0")


def _dec_or_none(value: object) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return to_decimal(value)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ------------------------------------------------------------------ FR-043 / 044 课堂利润桥
@dataclass(frozen=True)
class ClassroomProfitResult:
    status: str  # OK | RATE_UNDEFINED | STOPPED
    bridge: ProfitBridge | None
    fee_scope: tuple[FeeScopeItem, ...]
    usd_cost: Decimal | None
    fx_rate: Decimal | None
    fx_date: str | None
    fx_source: str | None
    fx_direction: str
    stop_reason: str | None
    notes: tuple[str, ...]


def run_classroom_profit(
    *,
    price: object,
    discount: object = "0",
    refund: object = "0",
    cogs_cny: object = None,
    fx_rate: object = None,
    fx_date: object = None,
    fx_source: object = None,
    platform_fee: object = "0",
    fulfillment_fee: object = "0",
    ad_fee: object = "0",
) -> ClassroomProfitResult:
    """规格 §7.3.1 / FR-043 / FR-044：先校验汇率三要素，再折算 CNY 成本并算利润桥。"""
    notes: list[str] = [f"汇率方向固定：{FX_DIRECTION}；USD × rate = CNY，CNY ÷ rate = USD。"]

    rate = _dec_or_none(fx_rate)
    date_text = _text(fx_date)
    source_text = _text(fx_source)
    missing_fx: list[str] = []
    if rate is None or rate <= 0:
        missing_fx.append("汇率数值缺失或无效")
    if not date_text:
        missing_fx.append("fx_date（汇率日期）")
    if not source_text:
        missing_fx.append("fx_source（汇率来源）")
    if missing_fx:
        return ClassroomProfitResult(
            "STOPPED", None, (), None, rate, date_text, source_text, FX_DIRECTION,
            "缺汇率 / 汇率三要素不全：" + "、".join(missing_fx) + "；停止，不使用今天汇率或默认按 1（ACC-029）",
            tuple(notes + ["缺汇率不输出利润桥与贡献率，也不按 0 计成本。"]),
        )

    cogs = _dec_or_none(cogs_cny)
    if cogs is None:
        return ClassroomProfitResult(
            "STOPPED", None, (), None, rate, date_text, source_text, FX_DIRECTION,
            "商品成本（CNY）缺失或非法；停止，不按 0 处理",
            tuple(notes),
        )
    usd_cost = quantize_cent(cogs / rate)
    notes.append(f"{cogs} CNY ÷ {rate} = {usd_cost} USD（汇率日期 {date_text}，来源 {source_text}）。")

    bridge = build_profit_bridge(
        price=price,
        discount=discount,
        refund=refund,
        product_cost=usd_cost,
        platform_fee=platform_fee,
        fulfillment_fee=fulfillment_fee,
        ad_fee=ad_fee,
    )
    if bridge.status == "INCOMPLETE":
        return ClassroomProfitResult(
            "STOPPED", bridge, (), usd_cost, rate, date_text, source_text, FX_DIRECTION,
            bridge.note,
            tuple(notes),
        )
    status = "RATE_UNDEFINED" if bridge.status == "RATE_UNDEFINED" else "OK"
    notes.append("净销售 = 标价 − 折扣 − 退款；贡献利润 = 净销售 − 商品成本 − 平台费 − 履约费 − 广告费；贡献率 = 贡献利润 ÷ 净销售。")
    if status == "RATE_UNDEFINED":
        notes.append("净销售 ≤ 0，贡献率返回 null，不输出 0% 或无穷大结论。")
    notes.append("头程与管理费未提供，扣费范围表标「未知」，不得当作 0；本结果为管理分析口径，不是完整净利润。")
    return ClassroomProfitResult(
        status, bridge, build_classroom_fee_scope(bridge), usd_cost,
        rate, date_text, source_text, FX_DIRECTION, bridge.note, tuple(notes),
    )


def classroom_sensitivity_from_result(result: ClassroomProfitResult, *, delta: object = "50") -> dict[str, Any]:
    """基于课堂利润桥基准做单因素敏感性（FR-053：每次只改一个因素，其余不变）。"""
    delta_dec = _dec_or_none(delta)
    if delta_dec is None or delta_dec <= 0:
        return {"status": "UNAVAILABLE", "delta": None, "rows": (), "note": "变动量必须为正数"}
    if result.status != "OK" or result.bridge is None:
        return {"status": "UNAVAILABLE", "delta": delta_dec, "rows": (), "note": "课堂利润桥基准不可用（缺汇率/缺成本/净销售≤0）"}
    bridge = result.bridge
    try:
        rows = run_sensitivity(
            price=bridge.price, discount=bridge.discount, refund=bridge.refund,
            product_cost=bridge.product_cost, platform_fee=bridge.platform_fee,
            fulfillment_fee=bridge.fulfillment_fee, ad_fee=bridge.ad_fee,
            delta=delta_dec,
        )
    except Exception as exc:  # noqa: BLE001 - 基准缺失/变动后不合法，显式不可用
        return {"status": "UNAVAILABLE", "delta": delta_dec, "rows": (), "note": f"敏感性不可用：{type(exc).__name__}: {exc}"}
    return {
        "status": "OK",
        "delta": delta_dec,
        "rows": rows,
        "note": (
            "退款 / 广告费 / 商品成本各 +delta，利润同幅下降，但责任动作不同；"
            "退款变动不自动冲回商品成本（FR-052）。"
        ),
    }


# ------------------------------------------------------------------ FR-050 差异排序三维度
@dataclass(frozen=True)
class DifferencePriority:
    impact_scale: str  # 金额影响规模（绝对差额或敞口）
    impact_amount: Decimal | None
    evidence_completeness: str  # 完整 / 部分 / 缺失
    resolution_deadline: str  # 立即 / 本期 / 后续 / 无需处理
    actionability: int  # 0~3，越大越需优先处理
    sort_key: tuple[Decimal, int, str]


def classify_difference_priority(
    *,
    diff: Decimal | None,
    exposure_amount: Decimal | None,
    actual_record_ids: Sequence[str] = (),
    voucher_ids: Sequence[str] = (),
    evidence_status: str | None = None,
    classification: str = "difference",
    order_sn: str = "",
) -> DifferencePriority:
    """按规格 9.3.5 分别记录影响规模、证据完整度、解决期限；不按模型置信度排序。"""
    magnitude = abs(diff) if diff is not None else abs(exposure_amount or _ZERO)
    if diff is not None and diff != 0:
        impact_scale = "大额（≥100）" if magnitude >= 100 else ("中额（10~100）" if magnitude >= 10 else "小额（<10）")
    elif magnitude > 0:
        impact_scale = f"敞口 {magnitude}（金额待补）"
    else:
        impact_scale = "无金额影响"

    has_record = bool(actual_record_ids)
    has_voucher = bool(voucher_ids)
    verified = evidence_status == "verified"
    if has_record and has_voucher and verified:
        completeness = "完整（记录+凭证+已核验）"
    elif has_record and (has_voucher or verified):
        completeness = "部分（记录+凭证/核验其一）"
    elif has_record or has_voucher:
        completeness = "部分（仅记录或仅凭证）"
    else:
        completeness = "缺失（无原记录 ID / 凭证 ID）"

    actionability = {
        "difference": 3,
        "row_inflated": 3,
        "currency_mismatch": 3,
        "missing_actual": 2,
        "missing_expected": 2,
        "pending_actual_amount": 1,
        "pending_evidence": 1,
        "matched": 0,
    }.get(classification, 1)
    if actionability >= 3 and magnitude >= 100 and completeness.startswith("缺失"):
        deadline = "立即（金额大且取证缺口）"
    elif actionability >= 3:
        deadline = "本期（需取证）"
    elif actionability == 2:
        deadline = "本期（需补齐匹配）"
    elif actionability == 1:
        deadline = "后续（补证据/金额）"
    else:
        deadline = "无需处理"

    return DifferencePriority(
        impact_scale=impact_scale,
        impact_amount=quantize_cent(magnitude) if magnitude else _ZERO,
        evidence_completeness=completeness,
        resolution_deadline=deadline,
        actionability=actionability,
        sort_key=(-magnitude, -actionability, order_sn),
    )


# ------------------------------------------------------------------ FR-051 费用争议与费率版本
_DISPUTE_FIELDS = (
    "交易 ID", "费用类型", "日期与金额", "适用地区", "商品规格", "费率版本", "计算差额", "附件", "责任人",
)


@dataclass(frozen=True)
class FeeDisputeEvidence:
    status: str  # 待核对 | 证据清单已生成 | 无差异
    fee_rate_version: str | None
    fields: tuple[str, ...]
    items: tuple[dict[str, Any], ...]
    notes: tuple[str, ...]


def build_fee_dispute_evidence(
    differences: Sequence[Any],
    *,
    fee_rate_version: object = None,
    region: object = None,
    product_spec: object = None,
    attachments: object = None,
    owner: object = "财务",
) -> FeeDisputeEvidence:
    """生成费用争议证据清单；缺适用费率版本时只标「待核对」，不认定平台收费错误。"""
    version = _text(fee_rate_version)
    region_text = _text(region) or "未知（需核对适用地区）"
    spec_text = _text(product_spec) or "未知（需核对尺寸重量档）"
    attach_text = _text(attachments) or "待补（原始结算单 / 费率表 / 截图）"
    owner_text = _text(owner) or "财务"

    if not differences:
        return FeeDisputeEvidence("无差异", version, _DISPUTE_FIELDS, (), (
            "当前范围无金额差异；无需生成费用争议证据清单。",
        ))

    items: list[dict[str, Any]] = []
    for row in differences:
        diff = getattr(row, "diff", None)
        items.append({
            "交易 ID": getattr(row, "order_sn", "未知") or "未知",
            "费用类型": "待定性（平台费/履约费/退款/调账等，需按原记录核对）",
            "日期与金额": f"期间 {getattr(row, 'period', '未知') or '未知'}；预期 {getattr(row, 'expected_amount', None)} / 实际 {getattr(row, 'actual_amount', None)}",
            "适用地区": region_text,
            "商品规格": spec_text,
            "费率版本": version or "缺失（待核对）",
            "计算差额": str(diff) if diff is not None else "未知",
            "附件": attach_text,
            "责任人": owner_text,
            "原记录 ID": ", ".join(getattr(row, "actual_record_ids", ()) or ()) or "—",
            "凭证 ID": ", ".join(getattr(row, "voucher_ids", ()) or ()) or "—",
        })
    if not version:
        return FeeDisputeEvidence(
            "待核对", None, _DISPUTE_FIELDS, tuple(items), (
                "缺适用费率版本：只标记差异与待补清单，不认定平台收费错误（FR-051 / ACC-041）。",
                "尺寸重量变化可能导致费率档变化；退款、仓储、调整可能跨期结算；补齐费率版本与原记录后再由财务确认。",
                "禁止未经批准发起争议、修改账务或改变退款（FR-056）。",
            ),
        )
    return FeeDisputeEvidence(
        "证据清单已生成", version, _DISPUTE_FIELDS, tuple(items), (
            f"已按费率版本 {version} 生成争议证据清单；费用差异仍为待验证假设，未认定平台收费错误。",
            "需财务核对适用地区、商品尺寸重量档与费率版本一致性后确认；禁止自动发起争议或修改账务。",
        ),
    )


# ------------------------------------------------------------------ FR-052 退款成本回转
REFUND_TYPES: tuple[str, ...] = ("退回可售", "残次", "仅退款不退货")


@dataclass(frozen=True)
class RefundCostReversal:
    refund_type: str
    status: str  # 待补证据 | 有依据可评估 | 不自动冲回
    cost_reversal_basis: str
    inventory_disposition: str
    evidence_required: tuple[str, ...]
    note: str


def assess_refund_cost_reversal(
    refund_type: object,
    *,
    inspection_record: object = None,
    disposition_record: object = None,
    cost_reversal_evidence: object = None,
) -> RefundCostReversal:
    """按退款类型区分成本回转与存货处置；无检验/处置依据一律「待补证据」，不自动冲回净成本。"""
    rtype = _text(refund_type) or "未知"
    inspection = _text(inspection_record)
    disposition = _text(disposition_record)
    reversal_evidence = _text(cost_reversal_evidence)
    common = "课堂净成本为给定值，不代表通用退货会计；退款不自动冲回已核定净成本，除非另有退款对应成本冲回证据。"

    if rtype not in REFUND_TYPES:
        return RefundCostReversal(
            rtype, "待补证据", "未提供退款类型，不判断成本回转", "未提供退款类型，不判断存货处置",
            ("退款类型（退回可售 / 残次 / 仅退款不退货）", "检验记录或库存处置记录", "退款对应成本冲回证据（如主张冲回）"),
            "退款类型未知或非法：只标待补证据，不按可售回库或自动冲回成本。" + common,
        )

    if rtype == "退回可售":
        required = ("检验记录（确认可售状态与 repeat_sellable）", "库存处置/回库记录", "退款对应成本冲回证据（如主张冲回）")
        basis = "退回可售需检验确认可售与库存回库记录；有证据方可评估成本回转，不得仅凭退款单冲回净成本。"
        disposition_text = "按检验结论回库为可售库存；未取得检验/回库记录前不认定可售回转。"
        sufficient = bool(inspection and disposition)
    elif rtype == "残次":
        required = ("检验记录（残次/损毁判定）", "库存处置记录（报废/降级/返工）", "退款对应成本冲回证据（如主张冲回）")
        basis = "残次需检验判定与残次处置记录；不能按可售商品回滚成本。"
        disposition_text = "按处置记录走残次/报废/降级流程，不计入可售库存。"
        sufficient = bool(inspection and disposition)
    else:  # 仅退款不退货
        required = ("仅退款不退货业务依据", "库存处置记录（无实物回库）", "退款对应成本冲回证据（如主张冲回）")
        basis = "仅退款不退货无实物回库，商品成本不自动冲回；仅在有退款对应成本冲回证据时按证据评估。"
        disposition_text = "无实物回库，不作可售库存回转；存货处置须按业务记录说明。"
        sufficient = bool(disposition and reversal_evidence)

    if not sufficient:
        return RefundCostReversal(
            rtype, "待补证据", basis, disposition_text, required,
            "检验 / 库存处置 / 成本冲回证据不齐：只标待补证据，不自动冲回已核定净成本。" + common,
        )
    return RefundCostReversal(
        rtype, "不自动冲回" if not reversal_evidence else "有依据可评估",
        basis, disposition_text, required,
        (
            "已提供业务依据，但仍须财务确认成本回转口径；" if not reversal_evidence else
            "已提供退款对应成本冲回证据，按证据评估成本回转；"
        ) + common,
    )


# ------------------------------------------------------------------ FR-048 / 049 课堂对账演示
def build_classroom_reconciliation(
    *,
    order_sn: str,
    expected: object,
    actuals: Sequence[object],
    currency: str = "USD",
    period: str = "2026-01",
    transaction_type: str = "sale",
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """按匹配键构造课堂对账输入：支持一单多次结算（行膨胀），先匹配明细再比较预期与实际。"""
    exp = _dec_or_none(expected)
    if exp is None:
        raise ValueError("预期金额缺失或非法")
    expect_cents = int(quantize_cent(exp) * 100)
    order: dict[str, Any] = {
        "id": "CLASSROOM-1",
        "order_sn": order_sn,
        "order_time": f"{period}-15 10:00:00",
        "currency": currency.upper(),
        "amount": str(exp),
        "status_text": "已完成",
        "payment_status": "已支付",
        "refund_status": "无",
        "economics": {"gross_cents": expect_cents, "refund_cents": 0, "fee_cents": 0, "settlement_cents": expect_cents},
    }
    receivables: list[dict[str, Any]] = []
    for idx, raw in enumerate(actuals or (), start=1):
        amt = _dec_or_none(raw)
        if amt is None:
            continue
        receivables.append({
            "id": f"AR-CLASSROOM-{idx:02d}",
            "record_id": f"AR-CLASSROOM-{idx:02d}",
            "order_sn": order_sn,
            "transaction_type": transaction_type,
            "currency": currency.upper(),
            "due_amount": str(amt),
            "recorded_paid": None,
            "reversed_amount": None,
            "balance": None,
            "evidence_status": "legacy_unverified",
            "voucher_ids": [],
        })
    return [order], {order_sn: receivables}


def result_priorities(result: Any) -> dict[tuple[str, str], DifferencePriority]:
    """为结算对账结果的每类差异行生成排序三维度元数据（键：原单号 + 分类）。"""
    rows = (
        *getattr(result, "differences", ()),
        *getattr(result, "row_inflated", ()),
        *getattr(result, "currency_mismatch", ()),
        *getattr(result, "unmatched_expected", ()),
        *getattr(result, "unmatched_actual", ()),
        *getattr(result, "pending_evidence", ()),
    )
    return {
        (row.order_sn, row.classification): classify_difference_priority(
            diff=row.diff,
            exposure_amount=row.exposure_amount,
            actual_record_ids=row.actual_record_ids,
            voucher_ids=row.voucher_ids,
            evidence_status=row.evidence_status,
            classification=row.classification,
            order_sn=row.order_sn,
        )
        for row in rows
    }


def reconcile_classroom(
    *,
    order_sn: str,
    expected: object,
    actuals: Sequence[object],
    currency: str = "USD",
    period: str = "2026-01",
    fee_rate_version: object = None,
    region: object = None,
    product_spec: object = None,
    owner: object = "财务",
) -> dict[str, Any]:
    """课堂对账：复用同一确定性匹配规则，并生成差异排序元数据与费用争议证据清单。"""
    orders, receivables = build_classroom_reconciliation(
        order_sn=order_sn, expected=expected, actuals=actuals,
        currency=currency, period=period,
    )
    result = reconcile_settlement(orders, receivables)
    priorities = result_priorities(result)
    disputed_rows = [
        *result.differences,
        *(r for r in result.row_inflated if r.diff is not None and r.diff != 0),
    ]
    dispute = build_fee_dispute_evidence(
        disputed_rows, fee_rate_version=fee_rate_version, region=region,
        product_spec=product_spec, owner=owner,
    )
    return {"result": result, "priorities": priorities, "dispute": dispute}


__all__ = [
    "ClassroomProfitResult",
    "DifferencePriority",
    "FeeDisputeEvidence",
    "REFUND_TYPES",
    "RefundCostReversal",
    "assess_refund_cost_reversal",
    "build_classroom_reconciliation",
    "build_fee_dispute_evidence",
    "classify_difference_priority",
    "classroom_sensitivity_from_result",
    "reconcile_classroom",
    "result_priorities",
    "run_classroom_profit",
]
