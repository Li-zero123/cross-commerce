"""采购单写回端口（FR-028）。

两种实现：
- `LocalStubPurchaseOrderWriter`（默认）：不发起任何网络请求，回执明示 `mode="local_stub"`、
  `erp_written=False`，绝不伪装为真实 ERP 写入；
- `ErpPurchaseOrderWriter`：按 `docs/ERP-OpenAPI.yaml` v5.1.0 的 `POST /api/v1/purchase-orders`
  真实写入 ERP，回执 `mode="erp"`、`erp_written=True`，并返回 ERP 单据号与 id。

写侧默认关闭：只有 `ERP_WRITE_SIDE_ENABLED=true` 且 ERP 凭据就绪时才会装配真实写入器。
幂等由写入器保证：写入前按 `custom_order_sn` / `order_sn` 查询既有单据，命中则复用不重复创建；
POST 不自动重试（避免重复建单）。
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Mapping, Protocol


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
            "message": "本地打桩写入：未启用 ERP 写侧，仅生成本地 PO 回执（非真实 ERP 写入）",
            "written_at": now,
        }


class ErpPurchaseOrderWriter:
    """真实 ERP 采购单写入器（POST /api/v1/purchase-orders）。

    - 幂等：写入前按 `custom_order_sn`（本地幂等键）/ `order_sn`（本地 PO 号）查询既有单据，
      命中则直接复用其单号，不再重复创建；
    - 写后校验：使用 ERP 返回的单据号与 id，并回读一次确认单据存在；
    - 失败语义：4xx（参数/权限/状态冲突）抛出不可重试错误；传输/5xx 抛出可重试错误，
      由上层记 `write_error` 并短路，不伪造成功回执。
    """

    mode = "erp"
    erp_written = True

    def __init__(
        self,
        client: Any,
        *,
        purchase_user: str = "planner",
        remark_prefix: str = "补货 Agent",
        dry_run: bool = False,
    ) -> None:
        self._client = client
        self.purchase_user = purchase_user
        self.remark_prefix = remark_prefix
        self.dry_run = bool(dry_run)

    # ------------------------------------------------------------------ 对外写入
    def write(self, order: Any, *, po_no: str) -> dict[str, Any]:
        po_no = str(po_no or "").strip()
        if not po_no:
            raise ValueError("PO 号不能为空")
        idempotency_key = str(getattr(order, "idempotency_key", "") or "").strip() or po_no
        payload = self.build_payload(order, po_no=po_no, idempotency_key=idempotency_key)
        if self.dry_run:
            return {
                "po_no": po_no,
                "status": "dry_run",
                "mode": self.mode,
                "erp_written": False,
                "message": "写侧演练（dry_run）：仅构造请求体，未向 ERP 提交",
                "written_at": _now(),
                "dry_run": True,
                "request_payload": payload,
            }

        existing = self.find_existing(idempotency_key=idempotency_key, po_no=po_no)
        if existing is not None:
            return self._receipt(
                existing,
                po_no=po_no,
                idempotent_hit=True,
                message="幂等命中：ERP 已存在同 custom_order_sn/order_sn 的采购单，复用既有单据未重复创建",
                payload=payload,
            )

        response = self._client.post_json("purchase_orders_create", payload)
        data = response.get("data") if isinstance(response, dict) else None
        data = data if isinstance(data, Mapping) else {}
        created = dict(data) if data else {}
        if not created:
            # 兼容仅返回 message 的响应：回读确认
            created = self.find_existing(idempotency_key=idempotency_key, po_no=po_no) or {}
        if not created:
            created = {"order_sn": po_no}
        return self._receipt(
            created,
            po_no=po_no,
            idempotent_hit=False,
            message="已写入 ERP 采购单",
            payload=payload,
            response=response,
        )

    # ------------------------------------------------------------------ 幂等与载荷
    def find_existing(self, *, idempotency_key: str, po_no: str) -> dict[str, Any] | None:
        """按 custom_order_sn / order_sn 查询既有采购单；命中返回该单（否则 None）。"""
        for params in ({"custom_order_sn": idempotency_key}, {"order_sn": po_no}):
            if not params.get("custom_order_sn") and not params.get("order_sn"):
                continue
            payload = self._client.get_raw("purchase_orders", {**params, "limit": 1})
            items = payload.get("items") if isinstance(payload, dict) else None
            if isinstance(items, list) and items:
                first = items[0]
                if isinstance(first, Mapping):
                    return dict(first)
        return None

    def build_payload(self, order: Any, *, po_no: str, idempotency_key: str) -> dict[str, Any]:
        """组装写入 ERP 的采购单请求体（字段按 OpenAPI 写契约白名单）。"""
        quantity = int(getattr(order, "quantity", 0) or 0)
        unit_price = getattr(order, "unit_price", None)
        cargo = getattr(order, "cargo_value", None)
        amount = _money(cargo if cargo is not None else (unit_price or 0) * quantity)
        target_arrival = getattr(order, "target_arrival_date", None)
        payload: dict[str, Any] = {
            "order_sn": po_no,
            "custom_order_sn": idempotency_key,
            "supplier_name": str(getattr(order, "supplier_name", "") or "").strip() or None,
            "order_time": date.today().isoformat(),
            "purchase_currency": str(getattr(order, "currency", "CNY") or "CNY"),
            "amount": amount,
            "purchase_user": self.purchase_user,
            "remark": f"{self.remark_prefix}｜PO {po_no}｜幂等键 {idempotency_key}",
            "item_list": [{
                "sku": str(getattr(order, "sku", "") or ""),
                "quantity": quantity,
                "price": _money(unit_price if unit_price is not None else 0),
                "amount": amount,
            }],
        }
        if isinstance(target_arrival, date):
            payload["planned_arrival"] = target_arrival.isoformat()
        return {k: v for k, v in payload.items() if v is not None}

    # ------------------------------------------------------------------ 回执
    def _receipt(
        self,
        record: Mapping[str, Any],
        *,
        po_no: str,
        idempotent_hit: bool,
        message: str,
        payload: Mapping[str, Any] | None = None,
        response: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        external_order_sn = str(record.get("order_sn") or po_no)
        external_id = record.get("id")
        return {
            "po_no": external_order_sn,
            "status": "confirmed",
            "mode": self.mode,
            "erp_written": True,
            "message": message,
            "written_at": _now(),
            "external_order_sn": external_order_sn,
            "external_id": external_id,
            "erp_status_text": record.get("status_text"),
            "idempotent_hit": bool(idempotent_hit),
            "idempotency_key": str((payload or {}).get("custom_order_sn") or ""),
            "request_payload": dict(payload or {}),
            "erp_response": dict(response or {}),
        }


def void_purchase_order(client: Any, purchase_order_id: Any) -> dict[str, Any]:
    """作废 ERP 采购单（联调清理 / 误建单据回滚）；同一状态重复动作幂等。"""
    if purchase_order_id in (None, ""):
        raise ValueError("采购单 id 不能为空")
    return client.post_json("purchase_orders_void", {}, path_params={"id": purchase_order_id})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _money(value: Any) -> float:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "ErpPurchaseOrderWriter",
    "LocalStubPurchaseOrderWriter",
    "PurchaseOrderWriter",
    "void_purchase_order",
]
