"""采购单权威校验（FR-028）：审批通过后、写回之前必须通过的确定性校验。

规则（规格 FR-028.4）：
- 采购数量非法（≤0 或非整数）→ 拒绝；
- 供应商不在 ERP 主数据 → 拒绝；
- 供应商主数据不可用（无法校验）→ 拒绝（fail-closed，不跳过权威校验）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class AuthorityCheck:
    ok: bool
    code: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "code": self.code, "message": self.message}


def validate_purchase_order(
    *,
    supplier_code: Any,
    quantity: Any,
    supplier_master: Sequence[str] | None,
) -> AuthorityCheck:
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        return AuthorityCheck(
            ok=False,
            code="invalid_quantity",
            message=f"采购数量非法（≤0 或非整数：{quantity!r}）→ 拒绝写入",
        )
    code = str(supplier_code or "").strip()
    if not code:
        return AuthorityCheck(ok=False, code="supplier_missing", message="供应商缺失 → 拒绝写入")
    if supplier_master is None:
        return AuthorityCheck(
            ok=False,
            code="supplier_master_missing",
            message="供应商主数据不可用，无法完成权威校验 → 拒绝写入",
        )
    known = {str(item).strip() for item in supplier_master if str(item).strip()}
    if code not in known:
        return AuthorityCheck(
            ok=False,
            code="supplier_not_in_master",
            message=f"供应商 {code} 不在 ERP 主数据 → 拒绝写入",
        )
    return AuthorityCheck(
        ok=True,
        code="ok",
        message=f"权威校验通过：数量 {quantity} > 0，供应商 {code} 在 ERP 主数据内",
    )


__all__ = ["AuthorityCheck", "validate_purchase_order"]
