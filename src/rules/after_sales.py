"""退货率与低样本保护（FR-076；RET-001/002；§9.5.1）。

- 退货率 = 退货数量 ÷ 同口径履约数量（窗口与口径必须一致，由调用方保证）；
- 分母缺失或为 0 → 标「未知」，不补 0；
- 样本量不足（默认履约 < 50 件，阈值可配置）→ 低样本保护，不得据此判定商品质量问题。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from src.domain.money import percent

DEFAULT_MIN_FULFILLED_QTY = 50


@dataclass(frozen=True)
class ReturnRateResult:
    return_qty: int | None
    fulfilled_qty: int | None
    rate_pct: Decimal | None
    known: bool
    low_sample: bool
    quality_judgement_allowed: bool
    note: str | None

    @property
    def display_rate(self) -> str:
        if not self.known or self.rate_pct is None:
            return "未知"
        return f"{self.rate_pct}%"


def calculate_return_rate(
    return_qty: int | None,
    fulfilled_qty: int | None,
    *,
    min_fulfilled_qty: int = DEFAULT_MIN_FULFILLED_QTY,
) -> ReturnRateResult:
    if fulfilled_qty is None or return_qty is None or int(fulfilled_qty) <= 0:
        reason = "同口径履约数量缺失" if fulfilled_qty is None else "同口径履约数量为 0 或缺失"
        if return_qty is None:
            reason = "退货数量缺失"
        return ReturnRateResult(
            return_qty=return_qty,
            fulfilled_qty=fulfilled_qty,
            rate_pct=None,
            known=False,
            low_sample=False,
            quality_judgement_allowed=False,
            note=f"未知：{reason}，不补 0、不输出 0%",
        )
    qty = int(return_qty)
    fulfilled = int(fulfilled_qty)
    if qty < 0:
        raise ValueError(f"退货数量不能为负: {return_qty!r}")
    rate = percent(qty, fulfilled)
    low_sample = fulfilled < int(min_fulfilled_qty)
    note = None
    if low_sample:
        note = f"低样本：同口径履约 {fulfilled} 件 < {int(min_fulfilled_qty)} 件，不得据此判定商品质量问题（RET-002）"
    return ReturnRateResult(
        return_qty=qty,
        fulfilled_qty=fulfilled,
        rate_pct=rate,
        known=True,
        low_sample=low_sample,
        quality_judgement_allowed=not low_sample,
        note=note,
    )
