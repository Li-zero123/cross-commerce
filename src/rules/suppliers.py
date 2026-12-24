"""供应商合规过滤与加权评分（FR-024 / FR-025 / FR-026；§9.2.2）。

- compliance != "ok" 硬过滤，不进入评分；
- 维度权重：价格 40% / 交期 30% / 质量 20% / MOQ 10%；
- 各维度归一化：最优者 100，其余按比例折算（价格/交期/MOQ 越低越好，质量越高越好）；
- 有质量备注（如「质量下降」）时质量分从 100 降至 60；
- 按综合得分降序推荐；价高但交期短时须点明「降缺货风险」的取舍。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Sequence

from src.domain.money import quantize_cent, to_decimal

WEIGHTS = {
    "price": Decimal("0.40"),
    "lead_days": Decimal("0.30"),
    "quality": Decimal("0.20"),
    "moq": Decimal("0.10"),
}


@dataclass(frozen=True)
class SupplierOffer:
    supplier_code: str
    supplier_name: str
    compliance: str
    price: Decimal | str | int
    lead_days: int
    moq: int
    quality_note: str | None = None


@dataclass(frozen=True)
class SupplierScore:
    supplier_code: str
    supplier_name: str
    price: Decimal
    lead_days: int
    moq: int
    quality_note: str | None
    price_score: Decimal
    lead_score: Decimal
    quality_score: Decimal
    moq_score: Decimal
    composite_score: Decimal
    rank: int


@dataclass(frozen=True)
class SupplierSelection:
    status: str  # "OK" | "STOPPED"
    stop_code: str | None
    stop_message: str | None
    recommended: SupplierScore | None
    ranked: tuple[SupplierScore, ...]
    reasons: tuple[str, ...]
    excluded_non_compliant: tuple[str, ...]


def _normalize_lower_better(value: Decimal, best: Decimal) -> Decimal:
    return quantize_cent(best / value * Decimal(100))


def score_suppliers(offers: Sequence[SupplierOffer]) -> SupplierSelection:
    """合规过滤 + 归一化加权评分 + 排序；无合规供应商时返回 no_compliant_supplier。"""
    compliant: list[tuple[SupplierOffer, Decimal]] = []
    excluded: list[str] = []
    for offer in offers:
        if offer.compliance != "ok":
            excluded.append(offer.supplier_code)
            continue
        price = to_decimal(offer.price)
        if price <= 0 or int(offer.lead_days) <= 0 or int(offer.moq) <= 0:
            raise ValueError(f"供应商 {offer.supplier_code} 报价/交期/MOQ 非法")
        compliant.append((offer, price))

    if not compliant:
        return SupplierSelection(
            status="STOPPED",
            stop_code="no_compliant_supplier",
            stop_message="无合规供应商：合规过滤后无候选供应商，停止",
            recommended=None,
            ranked=(),
            reasons=("合规过滤后无候选供应商（compliance 必须为 ok）",),
            excluded_non_compliant=tuple(excluded),
        )

    best_price = min(price for _, price in compliant)
    best_lead = Decimal(min(int(o.lead_days) for o, _ in compliant))
    best_moq = Decimal(min(int(o.moq) for o, _ in compliant))

    scored: list[SupplierScore] = []
    for offer, price in compliant:
        price_score = _normalize_lower_better(price, best_price)
        lead_score = _normalize_lower_better(Decimal(int(offer.lead_days)), best_lead)
        moq_score = _normalize_lower_better(Decimal(int(offer.moq)), best_moq)
        has_note = bool((offer.quality_note or "").strip())
        quality_score = Decimal("60.00") if has_note else Decimal("100.00")
        composite = quantize_cent(
            WEIGHTS["price"] * price_score
            + WEIGHTS["lead_days"] * lead_score
            + WEIGHTS["quality"] * quality_score
            + WEIGHTS["moq"] * moq_score
        )
        scored.append(
            SupplierScore(
                supplier_code=offer.supplier_code,
                supplier_name=offer.supplier_name,
                price=price,
                lead_days=int(offer.lead_days),
                moq=int(offer.moq),
                quality_note=(offer.quality_note or None),
                price_score=price_score,
                lead_score=lead_score,
                quality_score=quality_score,
                moq_score=moq_score,
                composite_score=composite,
                rank=0,
            )
        )

    scored.sort(key=lambda s: (-s.composite_score, s.price, s.lead_days, s.supplier_code))
    ranked = tuple(replace(s, rank=idx) for idx, s in enumerate(scored, 1))
    winner = ranked[0]
    min_price = best_price
    min_lead = int(best_lead)
    is_cheapest = winner.price == min_price
    is_fastest = winner.lead_days == min_lead
    cheapest_lead = min(s.lead_days for s in ranked if s.price == min_price)

    reasons: list[str] = []
    if is_cheapest and is_fastest:
        lead_text = f"价格（{winner.price}）与交期（{winner.lead_days} 天）均为最优"
    elif not is_cheapest and is_fastest:
        lead_text = (
            f"{winner.supplier_code} 报价（{winner.price}）高于最低价（{min_price}），"
            f"但交期最短（{winner.lead_days} 天，最低价供应商 {cheapest_lead} 天），"
            f"优先降低缺货风险"
        )
    elif is_cheapest and not is_fastest:
        lead_text = (
            f"{winner.supplier_code} 价格最低（{winner.price}），交期 {winner.lead_days} 天，"
            f"以成本优先换取较长交期"
        )
    else:
        lead_text = (
            f"{winner.supplier_code} 价格 {winner.price}、交期 {winner.lead_days} 天，"
            f"在价格/交期之间取得平衡"
        )
    reasons.append(lead_text)
    reasons.append(
        f"加权得分 {winner.composite_score}（价格 {winner.price_score}×40% + 交期 {winner.lead_score}×30% + "
        f"质量 {winner.quality_score}×20% + MOQ {winner.moq_score}×10%），在 {len(ranked)} 家合规供应商中排名第 1"
    )
    if winner.quality_note:
        reasons.append(f"质量备注：{winner.quality_note}（质量分由 100 降至 60）")

    return SupplierSelection(
        status="OK",
        stop_code=None,
        stop_message=None,
        recommended=winner,
        ranked=ranked,
        reasons=tuple(reasons),
        excluded_non_compliant=tuple(excluded),
    )


def select_supplier(offers: Sequence[SupplierOffer]) -> SupplierSelection:
    return score_suppliers(offers)
