"""对账匹配、行膨胀检查与差异排序（FR-048~FR-051；§9.3.4~§9.3.6）。

- 匹配键：订单号 + 交易类型 + 币种 + 周期；
- 一单可多次结算 / 多次退款：按匹配键聚合，标记行膨胀（row_inflated），不直接拿周期总额相减；
- 先确认收/扣符号语义（effect=income/deduction）；符号缺失 → 待核对，不猜测；
- 缺适用费率版本 → 只标记差异，不认定平台收费错误；
- 差异排序：先金额影响、再可行动性。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from src.domain.money import quantize_cent, to_decimal

_SIGN_EFFECTS = {"income": Decimal("1"), "deduction": Decimal("-1")}
_ACTIONABILITY = {
    "confirmed_difference": 3,
    "missing_actual": 2,
    "missing_expected": 2,
    "pending_fee_rate_version": 2,
    "pending_sign_semantics": 0,
}


@dataclass(frozen=True)
class SettlementLine:
    order_sn: str
    transaction_type: str
    currency: str
    period: str
    amount: object  # 非负金额（正数大小），符号由 effect 表达
    record_id: str
    effect: str | None = None  # "income" 收 / "deduction" 扣；None → 符号语义未知
    fee_rate_version: str | None = None
    evidence_source: str | None = None


@dataclass(frozen=True)
class ReconciliationDiff:
    match_key: str
    order_sn: str
    transaction_type: str
    currency: str
    period: str
    expected_amount: Decimal | None
    actual_amount: Decimal | None
    difference: Decimal | None
    expected_record_ids: tuple[str, ...]
    actual_record_ids: tuple[str, ...]
    actual_row_count: int
    row_inflated: bool
    fee_rate_version: str | None
    evidence_source: str | None
    classification: str
    hypothesis: str
    next_step: str
    actionability: int


@dataclass(frozen=True)
class ReconciliationResult:
    total_keys: int
    matched_count: int
    diffs: tuple[ReconciliationDiff, ...]
    row_inflated_keys: tuple[str, ...]
    pending_sign_keys: tuple[str, ...]
    missing_fee_rate_keys: tuple[str, ...]


@dataclass(frozen=True)
class MissingDetailSummary:
    missing_count: int
    missing_order_sns: tuple[str, ...]
    note: str


def _match_key(line: SettlementLine) -> tuple[str, str, str, str]:
    return (line.order_sn, line.transaction_type, line.currency, line.period)


def _key_text(key: tuple[str, str, str, str]) -> str:
    return "|".join(key)


def signed_amount(line: SettlementLine) -> Decimal | None:
    """按 effect 转带符号金额；effect 缺失或无法识别返回 None（先确认符号语义）。"""
    factor = _SIGN_EFFECTS.get((line.effect or "").strip().lower())
    if factor is None:
        return None
    amount = to_decimal(line.amount)
    if amount < 0:
        raise ValueError(f"金额应为非负数值（符号由 effect 表达）：record_id={line.record_id}")
    return amount * factor


def sort_diffs(diffs: Sequence[ReconciliationDiff]) -> list[ReconciliationDiff]:
    """先看金额影响（绝对差额降序），再看可行动性降序。"""

    def _sort_key(d: ReconciliationDiff) -> tuple[Decimal, int, str, str]:
        magnitude = abs(d.difference) if d.difference is not None else Decimal("-1")
        return (-magnitude, -d.actionability, d.order_sn, d.transaction_type)

    return sorted(diffs, key=_sort_key)


def _first_non_empty(values: Sequence[str | None]) -> str | None:
    for value in values:
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def reconcile(
    expected: Sequence[SettlementLine], actual: Sequence[SettlementLine]
) -> ReconciliationResult:
    expected_groups: dict[tuple[str, str, str, str], list[SettlementLine]] = {}
    actual_groups: dict[tuple[str, str, str, str], list[SettlementLine]] = {}
    for line in expected:
        expected_groups.setdefault(_match_key(line), []).append(line)
    for line in actual:
        actual_groups.setdefault(_match_key(line), []).append(line)

    keys = sorted(set(expected_groups) | set(actual_groups))
    diffs: list[ReconciliationDiff] = []
    matched = 0
    inflated_keys: list[str] = []
    pending_sign_keys: list[str] = []
    missing_fee_rate_keys: list[str] = []

    for key in keys:
        exp_lines = expected_groups.get(key, [])
        act_lines = actual_groups.get(key, [])
        key_text = _key_text(key)
        exp_ids = tuple(str(line.record_id) for line in exp_lines)
        act_ids = tuple(str(line.record_id) for line in act_lines)
        expanded = len(act_lines) > 1
        if expanded:
            inflated_keys.append(key_text)
        # 费率版本属于结算明细（实际侧）；预期订单通常不携带，不能拿预期侧掩盖实际侧缺失
        fee_version = _first_non_empty([line.fee_rate_version for line in act_lines])
        evidence_source = _first_non_empty([*(line.evidence_source for line in act_lines), *(line.evidence_source for line in exp_lines)])
        exp_signed_values = [signed_amount(line) for line in exp_lines]
        act_signed_values = [signed_amount(line) for line in act_lines]
        exp_known = all(v is not None for v in exp_signed_values)
        act_known = all(v is not None for v in act_signed_values)
        exp_total = quantize_cent(sum((v for v in exp_signed_values if v is not None), Decimal("0"))) if exp_known else None
        act_total = quantize_cent(sum((v for v in act_signed_values if v is not None), Decimal("0"))) if act_known else None

        base = {
            "match_key": key_text,
            "order_sn": key[0],
            "transaction_type": key[1],
            "currency": key[2],
            "period": key[3],
            "expected_record_ids": exp_ids,
            "actual_record_ids": act_ids,
            "actual_row_count": len(act_lines),
            "row_inflated": expanded,
            "fee_rate_version": fee_version,
            "evidence_source": evidence_source,
        }

        # 1) 符号语义未知：不猜测方向，先标待核对
        if (exp_lines and not exp_known) or (act_lines and not act_known):
            pending_sign_keys.append(key_text)
            diffs.append(
                ReconciliationDiff(
                    **base,
                    expected_amount=exp_total,
                    actual_amount=act_total,
                    difference=None,
                    classification="pending_sign_semantics",
                    hypothesis="金额收/扣符号语义未确认，暂不比较预期与实际",
                    next_step="先确认结算明细的收/扣符号语义（effect=income/deduction）后再对账",
                    actionability=_ACTIONABILITY["pending_sign_semantics"],
                )
            )
            continue

        # 2) 只有预期或只有实际
        if not act_lines:
            difference = quantize_cent(Decimal("0") - (exp_total or Decimal("0")))
            diffs.append(
                ReconciliationDiff(
                    **base,
                    expected_amount=exp_total,
                    actual_amount=Decimal("0.00"),
                    difference=difference,
                    classification="missing_actual",
                    hypothesis="结算侧未找到匹配记录（待验证：跨期、交易类型或币种不一致）",
                    next_step="核对结算周期/交易类型/币种是否一致，按原单号补查结算明细",
                    actionability=_ACTIONABILITY["missing_actual"],
                )
            )
            continue
        if not exp_lines:
            difference = quantize_cent((act_total or Decimal("0")) - Decimal("0"))
            diffs.append(
                ReconciliationDiff(
                    **base,
                    expected_amount=Decimal("0.00"),
                    actual_amount=act_total,
                    difference=difference,
                    classification="missing_expected",
                    hypothesis="订单/预期侧无匹配记录（待验证：跨期结算或错配）",
                    next_step="核对订单号、交易类型与周期，确认是否跨期或错配",
                    actionability=_ACTIONABILITY["missing_expected"],
                )
            )
            continue

        # 3) 双边存在：按匹配键聚合后比较
        assert exp_total is not None and act_total is not None
        difference = quantize_cent(act_total - exp_total)
        if difference == 0:
            matched += 1
            continue
        if not fee_version:
            missing_fee_rate_keys.append(key_text)
            diffs.append(
                ReconciliationDiff(
                    **base,
                    expected_amount=exp_total,
                    actual_amount=act_total,
                    difference=difference,
                    classification="pending_fee_rate_version",
                    hypothesis="缺适用费率版本：只标记差异，不认定平台收费错误",
                    next_step="补齐适用地区/日期/商品规格对应的费率版本后再复核",
                    actionability=_ACTIONABILITY["pending_fee_rate_version"],
                )
            )
            continue
        diffs.append(
            ReconciliationDiff(
                **base,
                expected_amount=exp_total,
                actual_amount=act_total,
                difference=difference,
                classification="confirmed_difference",
                hypothesis="待验证假设：费率档、尺寸重量变化或跨期结算差异（尚未认定责任方）",
                next_step="按原单号与原记录 ID 回溯结算明细与费率版本，形成可复核证据",
                actionability=_ACTIONABILITY["confirmed_difference"],
            )
        )

    return ReconciliationResult(
        total_keys=len(keys),
        matched_count=matched,
        diffs=tuple(sort_diffs(diffs)),
        row_inflated_keys=tuple(inflated_keys),
        pending_sign_keys=tuple(pending_sign_keys),
        missing_fee_rate_keys=tuple(missing_fee_rate_keys),
    )


def summarize_missing_details(
    records: Sequence[Mapping[str, Any]], required_fields: Sequence[str]
) -> MissingDetailSummary:
    """统计缺经济明细的记录，输出需补齐的订单范围；缺成本不按 0 当作完整利润。"""
    missing: list[str] = []
    for record in records:
        if any(record.get(field) is None or record.get(field) == "" for field in required_fields):
            missing.append(str(record.get("order_sn") or record.get("record_id") or "<unknown>"))
    return MissingDetailSummary(
        missing_count=len(missing),
        missing_order_sns=tuple(missing),
        note="缺经济明细的订单不得按 0 成本当作完整利润；需补齐后再核算（待核对）",
    )
