"""采购单写回端口（FR-028）。

事实约束：本期只接入 ERP 的只读 GET 契约（`docs/ERP-OpenAPI.yaml` v5.1.0 虽列出采购/发票等写接口，
但本项目按范围决策不启用写侧，`ERPAdapter`/`ERPClient` 均未实现写方法；唯一 POST 为认证换取 access-token）。
因此按规格验收条目 ACC-015「ERP 写入（打桩）→ PO-2026-0001」提供本地打桩写入器：

- `LocalStubPurchaseOrderWriter` 不发起任何网络请求，回执明示 `mode="local_stub"`、
  `erp_written=False`，绝不伪装为真实 ERP 写入；
- 幂等由调用方（`ReplenishmentAgent`）按幂等键分配 PO 号并复用：同键只生成一次 PO 号；
- 后续若启用 ERP 采购写接口，只需实现同一 `write(order, po_no=...)` 协议注入替换，
  权威校验、幂等、状态流转与到货跟踪逻辑无需改动。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Protocol


class PurchaseOrderWriter(Protocol):
    mode: str

    def write(self, order: Any, *, po_no: str) -> dict[str, Any]:
        """写入采购单并返回回执字典（po_no / status / message / mode / erp_written / written_at）。"""


class LocalStubPurchaseOrderWriter:
    """本地打桩写入器：只生成本地回执，不含任何网络调用。"""

    mode = "local_stub"
    erp_written = False

    def write(self, order: Any, *, po_no: str) -> dict[str, Any]:
        if not str(po_no or "").strip():
            raise ValueError("PO 号不能为空")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return {
            "po_no": str(po_no).strip(),
            "status": "confirmed",
            "mode": self.mode,
            "erp_written": False,
            "message": "本地打桩写入：ERP 未提供采购写接口，仅生成本地 PO 回执（非真实 ERP 写入）",
            "written_at": now,
        }


__all__ = ["LocalStubPurchaseOrderWriter", "PurchaseOrderWriter"]
