"""写侧（ERP 采购写回）状态口径的统一来源（2026-12-26）。

背景：真实 ERP 写回（`POST /api/v1/purchase-orders`）已实现但默认关闭，此前多个页面
仍写死「写侧不启用 / 代码中不存在采购写接口」，与实现不符。本模块把口径集中到一处：

- `effective_write_side()`：合并环境变量（`ERP_WRITE_SIDE_ENABLED`，部署级）与页面开关
  （会话级）——任一为真即启用真实写入；两者默认都为假，保持「默认关闭」的安全口径；
- `write_mode_label()` / `write_side_note()`：按实际模式给出统一文案，
  真实写入时显示 ERP 单据号，本地打桩时显式标注 `erp_written=False`。
"""
from __future__ import annotations

from typing import Any

SESSION_KEY = "erp_write_side_ui"
# 供界面层 import 的别名（键名与 SESSION_KEY 一致，避免两处各写一个字符串）
WRITE_SIDE_SESSION_KEY = SESSION_KEY


def effective_write_side(settings: Any, *, session_flag: bool | None = None) -> bool:
    """真实写回是否启用：环境变量为部署级强制开关，页面开关为会话级开关。"""
    env_on = bool(getattr(settings, "write_side_enabled", False))
    ui_on = bool(session_flag)
    return env_on or ui_on


def write_side_state(settings: Any, *, session_flag: bool | None = None) -> dict[str, Any]:
    """写侧状态摘要（供页面展示与运行索引记录）。"""
    enabled = effective_write_side(settings, session_flag=session_flag)
    credentials_ready = bool(getattr(settings, "erp_credentials_ready", lambda: False)())
    return {
        "enabled": enabled,
        "credentials_ready": credentials_ready,
        "mode": "erp" if enabled and credentials_ready else "local_stub",
        "env_enabled": bool(getattr(settings, "write_side_enabled", False)),
        "session_enabled": bool(session_flag),
    }


def write_mode_label(mode: str | None) -> str:
    """写入模式短标签。"""
    return "真实写入 ERP" if mode == "erp" else "本地打桩"


def write_side_note(settings: Any, *, session_flag: bool | None = None) -> str:
    """写侧状态说明文案（不回显凭据）。"""
    state = write_side_state(settings, session_flag=session_flag)
    if state["enabled"] and not state["credentials_ready"]:
        return (
            "写侧已开启但 ERP 凭据未就绪（ERP_APP_ID / ERP_APP_SECRET）："
            "写回仍为本地打桩（erp_written=False），不产生真实 ERP 写入。"
        )
    if state["enabled"]:
        return (
            "写侧已开启：审批通过后会把采购单真实写入 ERP"
            "（POST /api/v1/purchase-orders，幂等键命中则复用既有单据），"
            "回执 erp_written=True、运行状态 EXECUTED，并展示 ERP 单据号。"
        )
    return (
        "写侧默认关闭：采购单写回为本地打桩（erp_written=False），不产生真实 ERP 写入；"
        "可在侧栏「ERP 写侧」显式开启（仅本会话有效，需 ERP 凭据就绪）。"
    )


def write_receipt_caption(receipt: dict[str, Any] | None) -> str:
    """写回回执说明：真实写入显示 ERP 单据号，本地打桩显式标注。"""
    data = receipt or {}
    if data.get("erp_written"):
        ref = data.get("external_order_sn") or data.get("po_no") or "—"
        return f"已写入 ERP（{ref}）" + ("·幂等复用" if data.get("idempotent_hit") else "")
    if data.get("dry_run"):
        return "ERP 写侧演练（dry_run，未提交）"
    return "本地打桩 erp_written=False"


def resolve_purchase_writer(
    settings: Any, client: Any, *, session_flag: bool | None = None
) -> Any | None:
    """按当前写侧状态给出 resume 应使用的写入器。

    返回 `ErpPurchaseOrderWriter` 表示本次写回真实写入 ERP；返回 `None` 表示沿用
    Agent 装配时的默认写入器（写侧关闭时为本地打桩）。
    """
    state = write_side_state(settings, session_flag=session_flag)
    if state["enabled"] and state["credentials_ready"]:
        from src.adapters.purchase_order_writer import ErpPurchaseOrderWriter

        return ErpPurchaseOrderWriter(client, purchase_user="planner")
    return None


__all__ = [
    "SESSION_KEY",
    "WRITE_SIDE_SESSION_KEY",
    "effective_write_side",
    "resolve_purchase_writer",
    "write_mode_label",
    "write_receipt_caption",
    "write_side_note",
    "write_side_state",
]
