"""ERP 自家经营口径销量趋势测试（适配器 + Agent 口径隔离 + 写侧受控开关）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from src.adapters.erp_own_sales import ErpOwnSalesSource, trend_from_monthly
from src.adapters.erp_selection_data import ErpSelectionData
from src.adapters.purchase_order_writer import ErpPurchaseOrderWriter, LocalStubPurchaseOrderWriter
from src.agents.product_research import ProductResearchAgent, ResearchRequest
from src.agents.replenishment import ReplenishmentAgent
from src.agents.replenishment_inputs import build_demo_inputs
from src.control.approvals import ApprovalMachine
from src.control.ledger import ActionLedger
from src.interface.write_side import (
    effective_write_side,
    resolve_purchase_writer,
    write_receipt_caption,
    write_side_note,
    write_side_state,
)
from src.repositories.memory import MemoryDraftRepository


# ------------------------------------------------------------------ 假 ERP
class FakeOwnSalesErp:
    """模拟 ERP：products 匹配 + sales-report 月度聚合 + sales-orders 轻量探测。"""

    def __init__(self, *, products=None, monthly=None, order_counts=None, fail=()):
        self.products = products or []
        self.monthly = monthly or {}
        self.order_counts = order_counts or {}
        self.fail = set(fail)
        self.calls: list[tuple[str, dict]] = []

    def query_raw(self, key, params=None):
        p = dict(params or {})
        self.calls.append((key, p))
        if key in self.fail:
            raise RuntimeError(f"{key} down")
        if key == "products":
            q = str(p.get("q") or "").lower()
            rows = [
                r for r in self.products
                if q in str(r.get("name") or "").lower() or q in str(r.get("sku") or "").lower()
            ]
            return {"items": rows[: int(p.get("limit") or 50)], "total": len(rows)}
        if key == "sales_report":
            sku = str(p.get("sku") or "")
            rows = self.monthly.get(sku, [])
            return {"summary": {"headers": ["期间", "订单数"], "rows": rows}}
        if key == "sales_orders":
            sku = str(p.get("q") or "")
            total = int(self.order_counts.get(sku, 0))
            limit = int(p.get("limit") or 100)
            return {"items": [], "total": total}
        raise AssertionError(f"unexpected key {key}")


def _monthly_rows(pairs):
    return [[f"{month} · USD", orders, "0.00", "MIMI Apparel US"] for month, orders in pairs]


# ------------------------------------------------------------------ 趋势判定
def test_trend_from_monthly_uses_same_thresholds_as_google_trends():
    # 4 个点：前半段均值 10，后半段均值 (10+20)/2=15 → 增长 50%
    up, growth, formula, peaks, evidence = trend_from_monthly(
        {"2026-01": 10.0, "2026-02": 10.0, "2026-03": 10.0, "2026-04": 20.0}
    )
    assert up == "up" and growth == 50.0 and "× 100" in formula
    assert peaks[0]["label"] == "2026-04"
    assert evidence["threshold"] == "上升 > ×1.1；下降 < ×0.9"

    down, growth2, _, _, _ = trend_from_monthly(
        {"2026-01": 20.0, "2026-02": 20.0, "2026-03": 20.0, "2026-04": 10.0}
    )
    assert down == "down" and growth2 == -25.0

    stable, _, _, _, _ = trend_from_monthly(
        {"2026-01": 10.0, "2026-02": 10.0, "2026-03": 10.0, "2026-04": 11.0}
    )
    assert stable == "stable"


def test_trend_from_monthly_refuses_direction_when_samples_insufficient():
    direction, growth, formula, peaks, _ = trend_from_monthly({"2026-01": 10.0, "2026-02": 12.0})
    assert direction is None and growth is None
    assert "不足" in formula and peaks


# ------------------------------------------------------------------ 适配器
def test_own_sales_source_aggregates_monthly_report_and_labels_own_store_caliber():
    erp = FakeOwnSalesErp(
        products=[{"sku": "TEE-RD-S", "name": "纯棉圆领T恤"}],
        monthly={"TEE-RD-S": _monthly_rows([
            ("2026-01", 10), ("2026-02", 10), ("2026-03", 10), ("2026-04", 30),
        ])},
        order_counts={"TEE-RD-S": 60},
    )
    source = ErpOwnSalesSource(erp)
    payload = source.fetch_own_store_trend(
        ["TEE-RD-S"], date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is not None
    assert payload["caliber"] == "own_store"
    assert "自家经营口径" in payload["source"]
    assert payload["direction"] == "up" and payload["growth"] == 100.0
    assert payload["months"] == 4
    assert payload["skus_with_sales"] == ["TEE-RD-S"]
    assert [row["date"] for row in payload["series"]] == ["2026-01", "2026-02", "2026-03", "2026-04"]


def test_own_sales_source_skips_skus_without_orders_and_reports_empty():
    erp = FakeOwnSalesErp(
        products=[{"sku": "A-1", "name": "T恤"}],
        monthly={},
        order_counts={},
    )
    source = ErpOwnSalesSource(erp)
    assert source.fetch_own_store_trend(["A-1"], date_from="2026-01-01", date_to="2026-04-30") is None
    assert "均无成交" in (source.last_error or "")
    # 空 SKU 只做轻量探测，不发起服务端月度聚合
    assert [k for k, _ in erp.calls] == ["sales_orders"]


def test_own_sales_source_falls_back_to_client_order_aggregation():
    class _NoReportErp(FakeOwnSalesErp):
        def query_raw(self, key, params=None):
            if key == "sales_report":
                raise RuntimeError("report down")
            if key == "sales_orders":
                sku = str((params or {}).get("q") or "")
                if int((params or {}).get("limit") or 100) == 1:
                    return {"items": [], "total": 2}
                return {"items": [
                    {"order_time": "2026-01-15 10:00:00",
                     "item_list": [{"sku": sku, "quantity": 3}]},
                ], "total": 2}
            return super().query_raw(key, params)

    erp = _NoReportErp(products=[{"sku": "TEE-RD-S", "name": "纯棉圆领T恤"}])
    source = ErpOwnSalesSource(erp)
    payload = source.fetch_own_store_trend(
        ["TEE-RD-S"], date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is not None
    assert "sales-orders" in payload["source"]
    assert payload["series"][0]["value"] == 3.0


# ------------------------------------------------------------------ 选品适配器
def test_selection_data_matches_products_before_own_store_trend():
    erp = FakeOwnSalesErp(
        products=[{"sku": "TEE-RD-S", "name": "纯棉圆领T恤"}],
        monthly={"TEE-RD-S": _monthly_rows([
            ("2026-01", 10), ("2026-02", 12), ("2026-03", 11), ("2026-04", 30),
        ])},
        order_counts={"TEE-RD-S": 63},
    )
    adapter = ErpSelectionData(erp)
    payload = adapter.fetch_own_store_trend(
        "纯棉", date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is not None
    assert payload["matched_skus"] == ["TEE-RD-S"]
    assert payload["skus_queried"] == ["TEE-RD-S"]
    assert payload["direction"] == "up"

    # 关键词匹配不到商品时不发起销量查询
    erp2 = FakeOwnSalesErp(products=[{"sku": "TEE-RD-S", "name": "纯棉圆领T恤"}])
    adapter2 = ErpSelectionData(erp2)
    assert adapter2.fetch_own_store_trend("宠物饮水机", date_from="2026-01-01", date_to="2026-04-30") is None
    assert [k for k, _ in erp2.calls] == ["products"]


# ------------------------------------------------------------------ 自家 Top 竞品排名
def _monthly_rows_with_profit(pairs):
    """pairs: [(month, orders, profit_str)]"""
    return [[f"{month} · USD", orders, profit, "MIMI Apparel US"] for month, orders, profit in pairs]


def test_source_parses_profit_amounts_and_currency_from_report_rows():
    erp = FakeOwnSalesErp(
        monthly={"TEE-RD-S": _monthly_rows_with_profit([
            ("2026-01", 10, "1,140.47"), ("2026-02", 12, "2,340.17"),
        ])},
        order_counts={"TEE-RD-S": 22},
    )
    payload = ErpOwnSalesSource(erp).fetch_own_store_metrics(
        ["TEE-RD-S"], date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is not None
    row = payload["per_sku"][0]
    assert row["profit"] == pytest.approx(1140.47 + 2340.17)
    assert row["currency"] == "USD"
    assert row["metric"] == "orders"


def test_selection_data_ranks_own_store_skus_by_contribution_profit():
    erp = FakeOwnSalesErp(
        products=[
            {"sku": "TEE-OL-L", "name": "纯棉T恤 橄榄绿 L", "category": "服装/女装",
             "price": 60.0, "cost": 18.0, "brand": "远帆"},
            {"sku": "TEE-OL-M", "name": "纯棉T恤 橄榄绿 M", "category": "服装/女装",
             "price": 60.0, "cost": 18.0, "brand": "远帆"},
        ],
        monthly={
            "TEE-OL-L": _monthly_rows_with_profit([("2026-01", 10, "1,000.00")]),
            "TEE-OL-M": _monthly_rows_with_profit([("2026-01", 30, "900.00")]),
        },
        order_counts={"TEE-OL-L": 10, "TEE-OL-M": 30},
    )
    payload = ErpSelectionData(erp).fetch_own_store_metrics(
        "纯棉", date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is not None
    rows = payload["competitors"]
    # 利润高者排前（订单少但单均利润高）
    assert [r["sku"] for r in rows] == ["TEE-OL-L", "TEE-OL-M"]
    assert rows[0]["rank"] == 1 and rows[1]["rank"] == 2
    assert rows[0]["profit"] == pytest.approx(1000.0)
    assert rows[0]["profit_share_pct"] == pytest.approx(1000 / 1900 * 100, abs=0.05)
    assert rows[0]["orders_share_pct"] == pytest.approx(10 / 40 * 100, abs=0.05)
    # 商品主数据补齐
    assert rows[0]["name"] == "纯棉T恤 橄榄绿 L"
    assert rows[0]["category"] == "服装/女装"


def test_own_store_ranking_never_mixes_currencies():
    """不同币种的 SKU 不得直接加总或互相比占比。"""
    class _MixedCurrencyErp(FakeOwnSalesErp):
        def query_raw(self, key, params=None):
            if key == "sales_report":
                sku = str((params or {}).get("sku") or "")
                currency = "USD" if sku == "A-1" else "CNY"
                rows = [
                    [f"2026-01 · {currency}", 10, "100.00", "store"],
                    [f"2026-02 · {currency}", 10, "100.00", "store"],
                ]
                return {"summary": {"headers": [], "rows": rows}}
            return super().query_raw(key, params)

    erp = _MixedCurrencyErp(
        products=[{"sku": "A-1", "name": "纯棉T恤 A"}, {"sku": "B-1", "name": "纯棉T恤 B"}],
        order_counts={"A-1": 20, "B-1": 20},
    )
    payload = ErpSelectionData(erp).fetch_own_store_metrics(
        "纯棉", date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is not None
    rows = payload["competitors"]
    assert {r["currency"] for r in rows} == {"USD", "CNY"}
    # 同币种内占比各自为 100%，不得跨币种混合
    for r in rows:
        assert r["profit_share_pct"] == pytest.approx(100.0)
        assert r["orders_share_pct"] == pytest.approx(100.0)


def test_own_store_ranking_absent_without_sales():
    erp = FakeOwnSalesErp(
        products=[{"sku": "A-1", "name": "T恤"}], monthly={}, order_counts={},
    )
    adapter = ErpSelectionData(erp)
    payload = adapter.fetch_own_store_metrics(
        "T恤", date_from="2026-01-01", date_to="2026-04-30"
    )
    assert payload is None
    assert "均无成交" in (adapter.last_error or "")


# ------------------------------------------------------------------ Agent 口径隔离
class _FakeAmazon:
    last_error = ""
    last_total_results = 0

    def search(self, keyword, marketplace="US", limit=10):
        return []


class _FakeTrends:
    last_error = None

    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return None


class _FakeOwnStoreErp:
    """Agent 层的 ERP 假件：只提供自家销量趋势。"""

    last_error = None
    last_review_meta: dict = {}
    last_quote_meta: dict = {}

    def fetch_reviews(self, keyword, marketplace="US", max_reviews=5):
        return None

    def fetch_supplier_quotes(self, keyword, max_quotes=20):
        return None

    def fetch_own_store_trend(self, keyword, *, date_from, date_to):
        return {
            "series": [{"date": "2026-01", "value": 10.0}, {"date": "2026-02", "value": 10.0},
                       {"date": "2026-03", "value": 10.0}, {"date": "2026-04", "value": 30.0}],
            "months": 4, "direction": "up", "growth": 200.0,
            "peak_months": [{"label": "2026-04", "value": 30.0}],
            "formula": "test", "evidence": {},
            "source": "ERP 自家销量（sales-report 服务端月度聚合，自家经营口径）",
            "caliber": "own_store", "matched_skus": ["TEE-RD-S"], "skus_queried": ["TEE-RD-S"],
            "window": [date_from, date_to], "truncated": False,
        }


class _FakeOwnStoreMetricsErp(_FakeOwnStoreErp):
    """Agent 层 ERP 假件：提供自家销量趋势 + Top 竞品排名。"""

    def fetch_own_store_metrics(self, keyword, *, date_from, date_to):
        base = self.fetch_own_store_trend(keyword, date_from=date_from, date_to=date_to)
        if base is None:
            return None
        return {
            **base,
            "competitors": [
                {"rank": 1, "sku": "TEE-RD-S", "name": "纯棉圆领T恤", "category": "服装/女装",
                 "orders": 60, "profit": 1200.0, "currency": "USD",
                 "profit_share_pct": 100.0, "orders_share_pct": 100.0, "months": 4},
            ],
        }


def test_own_store_trend_is_attached_as_supplement_without_changing_market_direction():
    agent = ProductResearchAgent(
        amazon_source=_FakeAmazon(), trends_source=_FakeTrends(),
        erp_data=_FakeOwnStoreErp(),
    )
    run = agent.run(ResearchRequest(keyword="纯棉"))
    trend = run.stage("trend")
    # 市场口径仍为降级（Google Trends 不可用 → stable），自家口径只作为补充证据
    assert trend.status == "degraded"
    assert trend.data.get("direction") == "stable"
    own = trend.data["own_store_trend"]
    assert own["caliber"] == "own_store"
    assert own["direction"] == "up"
    assert "不等同全市场需求趋势" in own["note"]
    # 报告中必须标明口径，且不参与五维评分
    assert "ERP 自家经营口径趋势" in run.report_markdown
    assert "不等同全市场需求趋势" in run.report_markdown


def test_own_store_top_competitors_are_attached_without_changing_scores():
    """自家 Top 竞品排名只作补充证据：竞品统计与五维评分均不受影响。"""
    agent = ProductResearchAgent(
        amazon_source=_FakeAmazon(), trends_source=_FakeTrends(),
        erp_data=_FakeOwnStoreMetricsErp(),
    )
    run = agent.run(ResearchRequest(keyword="纯棉"))
    competitor = run.stage("competitor")
    own = competitor.data["own_store_competitors"]
    assert own["caliber"] == "own_store"
    assert own["count"] == 1
    assert own["competitors"][0]["sku"] == "TEE-RD-S"
    assert own["competitors"][0]["profit"] == 1200.0
    # 公开站竞品统计不受影响
    assert competitor.data.get("competitor_count") == 0
    # 报告单列小节并标明口径边界
    assert "ERP 自家经营口径 Top 竞品" in run.report_markdown
    assert "不等同全市场竞争格局" in run.report_markdown

    # 无 ERP 时评分完全一致（自家口径不参与五维加权）
    plain = ProductResearchAgent(
        amazon_source=_FakeAmazon(), trends_source=_FakeTrends(),
    ).run(ResearchRequest(keyword="纯棉"))
    score_with = run.stage("score").data
    score_without = plain.stage("score").data
    assert score_with["dimension_scores"] == score_without["dimension_scores"]
    assert score_with["grade"] == score_without["grade"]
    assert score_with["coverage_weight_pct"] == score_without["coverage_weight_pct"]


def test_legacy_adapter_without_metrics_still_gets_trend():
    """旧适配器只提供 fetch_own_store_trend 时仍能挂上趋势（向后兼容）。"""
    agent = ProductResearchAgent(
        amazon_source=_FakeAmazon(), trends_source=_FakeTrends(),
        erp_data=_FakeOwnStoreErp(),
    )
    run = agent.run(ResearchRequest(keyword="纯棉"))
    assert run.stage("trend").data["own_store_trend"]["direction"] == "up"
    assert "own_store_competitors" not in run.stage("competitor").data


# ------------------------------------------------------------------ 写侧受控开关
class _FakeSettings:
    def __init__(self, *, write_side_enabled=False, credentials=True):
        self.write_side_enabled = write_side_enabled
        self._credentials = credentials

    def erp_credentials_ready(self):
        return self._credentials


def test_write_side_defaults_to_disabled_and_env_switch_forces_enabled():
    settings = _FakeSettings()
    assert effective_write_side(settings) is False
    assert effective_write_side(settings, session_flag=True) is True
    assert effective_write_side(_FakeSettings(write_side_enabled=True)) is True
    # 环境变量开启时，页面开关关闭也不回退（部署级强制）
    assert effective_write_side(
        _FakeSettings(write_side_enabled=True), session_flag=False
    ) is True


def test_write_side_state_requires_credentials_for_real_write():
    state = write_side_state(_FakeSettings(credentials=False), session_flag=True)
    assert state["enabled"] is True
    assert state["credentials_ready"] is False
    assert state["mode"] == "local_stub"
    assert "凭据未就绪" in write_side_note(_FakeSettings(credentials=False), session_flag=True)

    ready = write_side_state(_FakeSettings(), session_flag=True)
    assert ready["mode"] == "erp"
    assert "真实写入 ERP" in write_side_note(_FakeSettings(), session_flag=True)


def test_resolve_purchase_writer_returns_real_writer_only_when_enabled():
    class _Client:
        pass

    settings = _FakeSettings()
    assert resolve_purchase_writer(settings, _Client(), session_flag=False) is None
    writer = resolve_purchase_writer(settings, _Client(), session_flag=True)
    assert isinstance(writer, ErpPurchaseOrderWriter)
    # 凭据未就绪时不装配真实写入器
    assert resolve_purchase_writer(
        _FakeSettings(credentials=False), _Client(), session_flag=True
    ) is None


def test_write_receipt_caption_distinguishes_real_write_from_stub():
    assert "已写入 ERP" in write_receipt_caption({"erp_written": True, "external_order_sn": "PO-1"})
    assert "幂等复用" in write_receipt_caption(
        {"erp_written": True, "external_order_sn": "PO-1", "idempotent_hit": True}
    )
    assert write_receipt_caption({}) == "本地打桩 erp_written=False"
    assert "dry_run" in write_receipt_caption({"dry_run": True})


def test_agent_resume_accepts_page_level_writer_override():
    """页面级开关通过 resume 参数切换写入器，不改动 Agent 共享实例。"""
    class _Recorder:
        mode = "erp"
        erp_written = True

        def __init__(self):
            self.written = []

        def write(self, order, *, po_no):
            self.written.append(po_no)
            return {"po_no": po_no, "status": "confirmed", "mode": "erp",
                    "erp_written": True, "external_order_sn": po_no, "message": "ok"}

    agent = ReplenishmentAgent(
        ledger=ActionLedger(), approvals=ApprovalMachine(), drafts=MemoryDraftRepository(),
    )
    assert isinstance(agent.purchase_writer, LocalStubPurchaseOrderWriter)
    run = agent.run(build_demo_inputs(), idempotency_key="K-WRITE-OVERRIDE")
    agent.approve(run.run_id, approver="采购经理")
    recorder = _Recorder()
    done = agent.resume(run.run_id, role="planner", purchase_writer=recorder)
    assert done.status == "EXECUTED"
    assert recorder.written
    assert done.purchase_order.write_receipt["erp_written"] is True
    assert done.purchase_order.write_mode == "erp"
    # 默认写入器未被替换（共享实例安全）
    assert isinstance(agent.purchase_writer, LocalStubPurchaseOrderWriter)


@pytest.mark.parametrize("payload", [None, {}])
def test_own_store_trend_degrades_explicitly_without_erp(payload):
    """ERP 无匹配 / 无销量时显式降级，不臆造趋势。"""
    erp = FakeOwnSalesErp(products=[], monthly={}, order_counts={})
    adapter = ErpSelectionData(erp)
    assert adapter.fetch_own_store_trend(
        "宠物饮水机", date_from="2026-01-01", date_to="2026-04-30"
    ) is None
    assert "未匹配到关键词" in (adapter.last_error or "")
