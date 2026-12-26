"""跨 Agent 运行索引记录构造（工作台首页 / 审批中心 / 全局审计共用）。

索引只保存摘要与定位信息，不替代各 Agent 的原始运行记录（补货检查点、财务
`finance_runs/`、选品报告），也不改变任何计算结论。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

AGENT_SUPPLY = "supply_chain"
AGENT_RESEARCH = "product_research"
AGENT_FINANCE = "finance"

AGENT_LABELS: dict[str, str] = {
    AGENT_SUPPLY: "智能供应链 Agent",
    AGENT_RESEARCH: "选品分析 Agent",
    AGENT_FINANCE: "财务对账 Agent",
}
AGENT_PAGES: dict[str, str] = {
    AGENT_SUPPLY: "智能供应链 Agent",
    AGENT_RESEARCH: "选品分析 Agent",
    AGENT_FINANCE: "财务对账 Agent",
}

_SUPPLY_STATUS_LABELS: dict[str, str] = {
    "OK": "已完成",
    "STOPPED": "已停止",
    "PENDING_APPROVAL": "待审批",
    "APPROVED": "已批准待执行",
    "REJECTED": "已驳回",
    "EXECUTED_LOCAL": "已执行（本地打桩）",
    "EXECUTED": "已执行（已写入 ERP）",
    "FAILED": "已失败",
}
_RESEARCH_STATUS_LABELS: dict[str, str] = {
    "COMPLETED": "已完成",
    "ABORTED": "提前终止",
}
_FINANCE_STATUS_LABELS: dict[str, str] = {
    "OK": "已完成",
    "RATE_UNDEFINED": "贡献率未定义",
    "INCOMPLETE": "数据不完整",
    "UNAVAILABLE": "不可用",
}

ATTENTION_STATUSES = frozenset({"STOPPED", "FAILED", "REJECTED", "ABORTED", "INCOMPLETE"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _short(text: Any, limit: int = 140) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _base_record(
    *,
    run_id: str,
    agent_key: str,
    kind: str,
    title: str,
    status: str,
    status_label: str,
    summary: str,
    input_summary: str = "",
    created_at: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": str(run_id),
        "agent_key": agent_key,
        "agent_label": AGENT_LABELS.get(agent_key, agent_key),
        "kind": kind,
        "title": title,
        "status": status,
        "status_label": status_label,
        "summary": _short(summary, 220),
        "input_summary": _short(input_summary, 180),
        "link_page": AGENT_PAGES.get(agent_key, ""),
        "meta": dict(meta or {}),
    }
    if created_at:
        record["created_at"] = created_at
    return record


def status_label(agent_key: str, status: str) -> str:
    if agent_key == AGENT_SUPPLY:
        return _SUPPLY_STATUS_LABELS.get(status, status)
    if agent_key == AGENT_RESEARCH:
        return _RESEARCH_STATUS_LABELS.get(status, status)
    return _FINANCE_STATUS_LABELS.get(status, status)


def needs_attention(record: Mapping[str, Any]) -> bool:
    return str(record.get("status") or "") in ATTENTION_STATUSES


def supply_run_record(run: Any) -> dict[str, Any]:
    status = str(getattr(run, "status", "") or "")
    stop_code = getattr(run, "stop_code", None)
    stop_message = getattr(run, "stop_message", None)
    metrics = dict(getattr(run, "decision_metrics", {}) or {})
    order = getattr(run, "purchase_order", None)
    approval = getattr(run, "approval", None)
    if status in ("STOPPED", "FAILED") and stop_code:
        summary = f"{stop_code}: {stop_message or ''}".strip()
    else:
        parts: list[str] = []
        qty = metrics.get("suggested_qty")
        cargo = metrics.get("cargo_value")
        route = metrics.get("approval_route")
        if qty is not None:
            parts.append(f"建议 {qty} 件")
        if cargo is not None:
            parts.append(f"货值 ¥{cargo}")
        if route:
            parts.append(f"审批路由 {route}")
        if order is not None and getattr(order, "po_no", None):
            parts.append(f"PO {order.po_no}")
        if approval is not None:
            parts.append(f"审批 {approval.state.value}")
        summary = " · ".join(parts) or _short(getattr(run, "explanation", ""))
    as_of = getattr(run, "as_of", None)
    meta: dict[str, Any] = {
        "sku": getattr(run, "sku", ""),
        "as_of": as_of.isoformat() if hasattr(as_of, "isoformat") else str(as_of or ""),
        "stop_code": stop_code,
        "approval_ref": approval.request_id if approval is not None else None,
        "approval_state": approval.state.value if approval is not None else None,
        "po_no": getattr(order, "po_no", None) if order is not None else None,
        "purchase_order_status": getattr(order, "status", None) if order is not None else None,
        "cargo_value": None if metrics.get("cargo_value") is None else str(metrics.get("cargo_value")),
        "source": getattr(run, "source", ""),
    }
    return _base_record(
        run_id=str(getattr(run, "run_id", "")),
        agent_key=AGENT_SUPPLY,
        kind="自动补货",
        title=f"{getattr(run, 'sku', '')} @ {meta['as_of']}",
        status=status,
        status_label=status_label(AGENT_SUPPLY, status),
        summary=summary,
        input_summary=(
            f"{getattr(run, 'source', '')} · 角色 {getattr(run, 'role', '')} · "
            f"自治档 {getattr(run, 'autonomy', '')}"
        ),
        meta=meta,
    )


def research_run_record(run: Any) -> dict[str, Any]:
    status = str(getattr(run, "status", "") or "")
    stages = tuple(getattr(run, "stages", ()) or ())
    degraded = sum(1 for s in stages if getattr(s, "degraded", False))
    cache_hits = tuple(getattr(run, "cache_hits", ()) or ())
    score: Any = None
    for s in stages:
        if getattr(s, "stage", "") == "score":
            data = getattr(s, "data", None)
            if isinstance(data, Mapping):
                score = data.get("total_score")
            break
    parts = [f"阶段 {len(stages)}/9", f"显式降级 {degraded}", f"缓存命中 {len(cache_hits)}"]
    if score is not None:
        parts.append(f"综合得分 {score}")
    aborted_reason = getattr(run, "aborted_reason", None)
    if status == "ABORTED" and aborted_reason:
        parts.append(f"终止：{aborted_reason}")
    keyword = str(getattr(run, "keyword", "") or "")
    marketplace = str(getattr(run, "marketplace", "") or "")
    return _base_record(
        run_id=str(getattr(run, "run_id", "")),
        agent_key=AGENT_RESEARCH,
        kind="九步选品调研",
        title=f"{keyword} @ {marketplace}",
        status=status,
        status_label=status_label(AGENT_RESEARCH, status),
        summary=" · ".join(parts),
        input_summary=f"{keyword} · 站点 {marketplace} · 缓存命中 {len(cache_hits)}",
        created_at=str(getattr(run, "created_at", "") or "") or None,
        meta={
            "keyword": keyword,
            "marketplace": marketplace,
            "degraded_stages": degraded,
            "cache_hits": len(cache_hits),
            "total_score": None if score is None else str(score),
            "aborted_reason": aborted_reason,
        },
    )


def finance_run_record(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    kind_raw = str(snapshot.get("kind") or "profit")
    profit = kind_raw == "profit"
    kind_label = "SKU 利润桥" if profit else "结算对账"
    summary_obj = snapshot.get("summary") or {}
    status = "OK"
    if profit and summary_obj.get("contribution_rate_pct") is None:
        status = "RATE_UNDEFINED"
    sku = str(snapshot.get("sku") or "")
    date_from = str(snapshot.get("date_from") or "")
    date_to = str(snapshot.get("date_to") or "")
    summary_text = str(snapshot.get("summary_text") or "").strip()
    if not summary_text:
        summary_text = f"{kind_label} 运行完成（{str(snapshot.get('source') or '')}）"
    return _base_record(
        run_id=str(snapshot.get("run_id") or ""),
        agent_key=AGENT_FINANCE,
        kind=kind_label,
        title=f"{sku or '全部 SKU'} @ {date_from}~{date_to}",
        status=status,
        status_label=status_label(AGENT_FINANCE, status),
        summary=summary_text,
        input_summary=(
            f"数据源 {snapshot.get('source') or '—'} · 口径版本 {snapshot.get('caliber_version') or '—'}"
        ),
        created_at=str(snapshot.get("recorded_at") or snapshot.get("observed_at") or "") or None,
        meta={
            "caliber_version": snapshot.get("caliber_version"),
            "observed_at": snapshot.get("observed_at"),
            "sku": sku,
            "date_from": date_from,
            "date_to": date_to,
            "source": snapshot.get("source"),
            "kind": kind_raw,
        },
    )


__all__ = [
    "AGENT_SUPPLY",
    "AGENT_RESEARCH",
    "AGENT_FINANCE",
    "AGENT_LABELS",
    "AGENT_PAGES",
    "ATTENTION_STATUSES",
    "status_label",
    "needs_attention",
    "supply_run_record",
    "research_run_record",
    "finance_run_record",
]
