"""金额与比率精度工具：统一 Decimal 定点数，零分母返回 None（null），禁止 0% 或无穷大。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable

CENT = Decimal("0.01")
_ONE_PCT = Decimal("100")
_ZERO = Decimal("0")


def to_decimal(value: object) -> Decimal:
    """把 str/int/Decimal 等安全转为 Decimal；None/空串/布尔值/非法值抛 ValueError。"""
    if isinstance(value, Decimal):
        return value
    if value is None or isinstance(value, bool):
        raise ValueError(f"无法解析为数值: {value!r}")
    if isinstance(value, str) and not value.strip():
        raise ValueError("空字符串不能参与数值计算")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"无法解析为数值: {value!r}") from exc


def quantize_cent(value: object) -> Decimal:
    """按分（0.01）四舍五入（ROUND_HALF_UP），仅用于展示或落库。"""
    return to_decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def cents_to_amount(cents: int) -> Decimal:
    """整分 → 元金额 Decimal（两位小数）。"""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise ValueError(f"分币必须为整数: {cents!r}")
    return (Decimal(cents) / Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP)


def amount_to_cents(value: object) -> int:
    """金额（字符串/Decimal）→ 整分，按分四舍五入。"""
    return int((quantize_cent(value) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def ratio(numerator: object, denominator: object) -> Decimal | None:
    """比率；分母为 0 返回 None（对应 JSON null），不做任何默认值填充。"""
    den = to_decimal(denominator)
    if den == _ZERO:
        return None
    return to_decimal(numerator) / den


def percent(numerator: object, denominator: object, *, places: str = "0.01") -> Decimal | None:
    """百分比数值（如 35.29 表示 35.29%）；分母为 0 返回 None。"""
    r = ratio(numerator, denominator)
    if r is None:
        return None
    return (r * _ONE_PCT).quantize(Decimal(places), rounding=ROUND_HALF_UP)


def format_percent(numerator: object, denominator: object, *, places: str = "0.01") -> str | None:
    """展示用百分比字符串；零分母返回 None，不返回 '0.00%'。"""
    pct = percent(numerator, denominator, places=places)
    if pct is None:
        return None
    return f"{pct}%"


def sum_amounts(values: Iterable[object]) -> Decimal:
    """金额求和后按分舍入。"""
    total = _ZERO
    for value in values:
        total += to_decimal(value)
    return total.quantize(CENT, rounding=ROUND_HALF_UP)
