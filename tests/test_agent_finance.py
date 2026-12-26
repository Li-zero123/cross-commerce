from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.adapters.llm_stub import UnavailableLLM
from src.agents.finance import (
    FinanceAgent,
    ProfitAnalysis,
    generate_finance_explanation,
    guard_llm_explanation,
    profit_facts_summary,
    recon_facts_summary,
)
from src.agents.finance_inputs import (
    build_demo_finance_inputs,
    build_erp_finance_inputs,
    query_payable_preview,
)
from src.domain.errors import ERPValidationError
from src.repositories.state_store import JsonStateStore


def _agent(tmp_path) -> FinanceAgent:
    return FinanceAgent(state_store=JsonStateStore(tmp_path / "state"))


# ------------------------------------------------------------------ 演示金样
def test_demo_profit_analysis_matches_doc_example(tmp_path):
    inputs = build_demo_finance_inputs()
    pa = _agent(tmp_path).analyze_profit(inputs, observed_at=datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc))
    assert isinstance(pa, ProfitAnalysis)
    sm = pa.summary
    assert sm.status == "OK"
    assert sm.included_orders == 3 and sm.total_orders == 4
    assert sm.gross == Decimal("190.00") and sm.refund == Decimal("40.00")
    assert sm.net_sales == Decimal("150.00")
    assert sm.fee == Decimal("15.00") and sm.cogs_usd == Decimal("15.00")
    assert sm.settlement == Decimal("135.00") and sm.contribution_profit == Decimal("120.00")
    assert sm.contribution_rate_pct == Decimal("80.00")
    assert sm.excluded_counts == {"MISSING_ECONOMICS": 1}
    assert pa.orders[-1].order_sn == "SO-DEMO-0004" and pa.orders[-1].status == "MISSING_ECONOMICS"
    assert {i.status for i in pa.fee_scope} == {"已扣", "已扣（合并）", "未扣", "未知"}

    assert pa.report is not None and pa.report.status == "MATCH"
    assert pa.report.report_contribution == Decimal("120.00")
    assert pa.report.computed_contribution == Decimal("120.00")
    assert pa.report.delta_contribution == Decimal("0.00")

    sens = pa.sensitivity
    assert sens.status == "OK" and sens.delta == Decimal("50")
    assert len(sens.rows) == 3
    for row in sens.rows:
        assert row.before_contribution == Decimal("120.00")
        assert row.after_contribution == Decimal("70.00")
    assert len({r.action_owner for r in sens.rows}) == 3

    assert "【事实（可复算）】" in pa.explanation
    assert "广告前" in pa.explanation and "不是完整净利润" in pa.explanation
    assert "非行均值" in pa.explanation
    assert pa.caliber_version == "fin-caliber-2026.12"
    assert pa.run_id.startswith("FIN-P-")
    assert pa.evidence["orders_evaluated"] == 4
    assert pa.evidence["status_counts"] == {"OK": 2, "REFUND": 1, "MISSING_ECONOMICS": 1}


def test_demo_recon_analysis(tmp_path):
    inputs = build_demo_finance_inputs()
    ra = _agent(tmp_path).reconcile(inputs)
    res = ra.result
    assert res.total_orders == 4
    assert res.sale_expectations == 2 and res.refund_orders == 1 and res.unpriced_orders == 1
    assert res.amount_matched == 1 and res.amount_matched_evidence_verified == 1
    assert len(res.differences) == 1 and len(res.unmatched_expected) == 0
    assert len(res.unmatched_actual) == 1 and len(res.row_inflated) == 0
    assert len(res.refund_checks) == 1 and len(res.unpriced) == 1

    diff = res.differences[0]
    assert diff.order_sn == "SO-DEMO-0001"
    assert diff.expected_amount == Decimal("100.00") and diff.actual_amount == Decimal("95.00")
    assert diff.diff == Decimal("5.00") and diff.diff_direction == "应收少记"
    assert diff.category == "hypothesis" and diff.verification == "待核实"
    assert diff.actual_record_ids == ("900101",) and diff.voucher_ids == ("900101",)
    assert res.matched_rows[0].order_sn == "SO-DEMO-0002"
    assert res.matched_rows[0].verification == "已结清（记录口径）"
    assert res.unmatched_actual[0].order_sn == "SO-DEMO-EXT-01"
    assert res.unmatched_actual[0].actual_amount == Decimal("30.00")
    assert res.refund_checks[0].check_status == "matched"
    assert res.unpriced[0].order_sn == "SO-DEMO-0004" and res.unpriced[0].ar_due_amount == Decimal("20.00")
    assert res.exposure_by_currency == {"USD": Decimal("35.00")}
    inv_by_sn = {row.order_sn: row for row in res.invoice_checks}
    assert inv_by_sn["SO-DEMO-0001"].check_status == "matched"
    assert inv_by_sn["SO-DEMO-0001"].valid_invoice_no == "CI-S-DEMO-0001"
    assert inv_by_sn["SO-DEMO-0001"].diff == Decimal("0.00")
    assert inv_by_sn["SO-DEMO-0002"].check_status == "draft_only"
    assert inv_by_sn["SO-DEMO-0003"].check_status == "voided_only"
    assert inv_by_sn["SO-DEMO-0004"].check_status == "unpriced_order"
    assert ra.evidence["invoice_status_counts"] == {
        "matched": 1, "draft_only": 1, "voided_only": 1, "unpriced_order": 1,
    }
    assert "商业发票逐单匹配" in ra.explanation

    assert "【对账范围与口径】" in ra.explanation
    assert "应收少记" in ra.explanation and "不认定平台收费错误" in ra.explanation
    assert "不是银行到账核对" in ra.explanation
    assert ra.run_id.startswith("FIN-R-")
    assert ra.evidence["differences"] == 1 and ra.evidence["unpriced_orders"] == 1


# ------------------------------------------------------------------ 回刷 / 历史
def test_refresh_delta_history_never_overwritten(tmp_path):
    agent = _agent(tmp_path)
    inputs = build_demo_finance_inputs()
    pa1 = agent.analyze_profit(inputs, observed_at=datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc))
    assert pa1.refresh_delta is None
    pa2 = agent.analyze_profit(inputs, observed_at=datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc))
    assert pa2.refresh_delta is not None
    assert pa2.refresh_delta.previous_run_id == pa1.run_id
    assert pa2.refresh_delta.changed is False
    assert pa2.run_id != pa1.run_id

    # 月末回刷：假设平台费被更新（O1 fee 10 → 8）→ 贡献利润 +2，旧结论仍保留
    orders = list(inputs.orders)
    first = dict(orders[0])
    first["economics"] = dict(first["economics"], fee_cents=800, settlement_cents=9200)
    orders[0] = first
    updated = replace(inputs, orders=tuple(orders))
    pa3 = agent.analyze_profit(updated, observed_at=datetime(2026, 2, 2, 12, 0, tzinfo=timezone.utc))
    assert pa3.summary.contribution_profit == Decimal("122.00")
    assert pa3.refresh_delta is not None and pa3.refresh_delta.changed is True
    deltas = {label: delta for label, _, _, delta in pa3.refresh_delta.metric_deltas}
    assert deltas["贡献利润(广告前)"] == "2.00"
    assert deltas["纳入订单数"] == "0"

    history = agent.history("profit")
    assert len(history) == 3
    old = next(r for r in history if r["run_id"] == pa1.run_id)
    assert old["summary"]["contribution_profit"] == "120.00"
    assert old["summary"]["fee"] == "15.00"
    assert old["observed_at"] == "2026-01-31T12:00:00+00:00"

    delta = agent.compare_runs(pa1.run_id, pa3.run_id)
    assert delta.changed is True and delta.previous_run_id == pa1.run_id
    assert {label: d for label, _, _, d in delta.metric_deltas}["贡献利润(广告前)"] == "2.00"
    assert any("旧结论保留在历史记录中" in n for n in delta.notes)


def test_compare_runs_rejects_cross_kind_and_missing(tmp_path):
    agent = _agent(tmp_path)
    inputs = build_demo_finance_inputs()
    pa = agent.analyze_profit(inputs)
    ra = agent.reconcile(inputs)
    with pytest.raises(ValueError):
        agent.compare_runs(pa.run_id, ra.run_id)
    with pytest.raises(ValueError):
        agent.compare_runs("NOPE", pa.run_id)
    assert agent.history("recon")[0]["run_id"] == ra.run_id
    assert agent.history("profit")[0]["run_id"] == pa.run_id


def test_recon_history_delta_and_save_false(tmp_path):
    agent = _agent(tmp_path)
    inputs = build_demo_finance_inputs()
    ra = agent.reconcile(inputs, save=False)
    assert agent.history() == []
    assert ra.refresh_delta is None
    ra1 = agent.reconcile(inputs)
    # 新增一笔差异（SO-DEMO-0002 应收改为 48）
    recs = dict(inputs.receivables)
    recs["SO-DEMO-0002"] = (dict(recs["SO-DEMO-0002"][0], due_amount="48.00", ordered_amount="48.00"),)
    updated = replace(inputs, receivables=recs)
    ra2 = agent.reconcile(updated)
    assert ra2.refresh_delta is not None and ra2.refresh_delta.previous_run_id == ra1.run_id
    deltas = {label: d for label, _, _, d in ra2.refresh_delta.metric_deltas}
    assert deltas["金额对平订单"] == "-1"
    assert deltas["差异笔数"] == "1"
    assert any("旧结论保留在历史记录中" in n for n in ra2.refresh_delta.notes)


def test_state_store_skips_corrupt_finance_run_and_bad_json(tmp_path):
    store = JsonStateStore(tmp_path / "state")
    bad_dir = tmp_path / "state" / "finance_runs"
    (bad_dir / "BROKEN.json").write_text("{not json", encoding="utf-8")
    (bad_dir / "NOTDICT.json").write_text("[1,2,3]", encoding="utf-8")
    agent = FinanceAgent(state_store=store)
    assert agent.history() == []
    inputs = build_demo_finance_inputs()
    pa = agent.analyze_profit(inputs)
    assert [r["run_id"] for r in agent.history()] == [pa.run_id]


# ------------------------------------------------------------------ 解释护栏 / LLM
def test_guard_llm_explanation_replaces_causal_claims():
    raw = "由于平台错误导致 SO-DEMO-0001 应收少记 5.00 元。SO-DEMO-0002 金额对平，差额 0.00 元，原因待验证。"
    guarded = guard_llm_explanation(raw, facts_summary="差异 1 单，金额 5.00 USD；金额对平 1 单")
    assert "由于平台错误" in guarded.replaced
    assert guarded.replaced_count == len(guarded.replaced) >= 1
    assert "无证据因果表述已替换" in guarded.text
    assert "差异事实：差异 1 单，金额 5.00 USD" in guarded.text
    assert "待验证" in guarded.text
    assert "SO-DEMO-0002 金额对平" in guarded.text
    assert "由于平台错误" not in guarded.text
    empty = guard_llm_explanation("", facts_summary="x")
    assert empty.text == "" and empty.replaced_count == 0


def test_generate_finance_explanation_modes():
    class FakeLLM:
        def __init__(self, text=None, exc=None):
            self._text = text
            self._exc = exc
            self.calls = 0

        def is_available(self):
            return True

        def complete(self, prompt, *, system=None):
            self.calls += 1
            if self._exc:
                raise self._exc
            return self._text

    det = "确定性解释：净销售 150.00，贡献利润（广告前）120.00，贡献率 80.00%。"
    guarded = generate_finance_explanation(
        FakeLLM("平台少结算了这笔钱。净销售 150.00，贡献利润（广告前）120.00。"),
        deterministic=det, facts_summary="净销售 150.00，贡献利润（广告前）120.00",
    )
    assert guarded.mode == "llm_guarded" and guarded.replaced == ("平台少结算",)
    assert "无证据因果表述已替换" in guarded.text and "差异事实" in guarded.text
    assert "平台少结算" not in guarded.text

    unavailable = generate_finance_explanation(UnavailableLLM(), deterministic=det, facts_summary="x")
    assert unavailable.mode == "deterministic" and unavailable.text == det
    assert "未配置 LLM" in (unavailable.note or "")

    failed = generate_finance_explanation(FakeLLM(exc=RuntimeError("boom")), deterministic=det, facts_summary="x")
    assert failed.mode == "llm_failed_fallback" and failed.text == det
    assert "RuntimeError" in (failed.note or "")

    empty = generate_finance_explanation(FakeLLM("   "), deterministic=det, facts_summary="x")
    assert empty.mode == "llm_failed_fallback" and empty.text == det


def test_facts_summaries(tmp_path):
    agent = _agent(tmp_path)
    inputs = build_demo_finance_inputs()
    pa = agent.analyze_profit(inputs, save=False)
    ra = agent.reconcile(inputs, save=False)
    facts = profit_facts_summary(pa.summary)
    assert "净销售 150.00" in facts and "广告前" in facts and "未分摊" in facts
    recon_facts = recon_facts_summary(ra.result)
    assert "金额对平 1 单" in recon_facts and "差异 1 单" in recon_facts
    assert "不等于已收款" in recon_facts


# ------------------------------------------------------------------ 真实 ERP 输入构造（伪 ERP）
class FakeERP:
    def __init__(self, *, orders, receivables=None, history=None, returns=None, invoices=None,
                 invoices_by_order=None, fail_invoice=None, report=None, rates=None, payables=None,
                 fail_ar=None, fail_extra=None):
        self.orders = orders
        self.receivables = receivables or {}
        self.history = history or {}
        self.returns = returns or {}
        self.invoices = invoices or {"draft": 1, "confirmed": 2, "void": 3}
        self.invoices_by_order = invoices_by_order or {}
        self.fail_invoice = set(fail_invoice or ())
        self.report = report or {"source_count": 1, "metrics": [["贡献利润（USD）", "1.00", "未扣广告"]]}
        self.rates = rates or {"items": [{"base_currency": "USD", "quote_currency": "CNY", "rate": "7.12"}], "total": 1}
        self.payables = payables or {}
        self.fail_ar = set(fail_ar or ())
        self.fail_extra = set(fail_extra or ())
        self.calls: list[tuple[str, dict]] = []

    def query_raw(self, key, params=None):
        p = dict(params or {})
        self.calls.append((key, p))
        if key == "sales_orders":
            items = list(self.orders)
            if p.get("q"):
                q = p["q"]
                items = [o for o in items if any(i.get("sku") == q for i in o.get("item_list", []))]
            total = len(items)
            off, lim = int(p.get("offset", 0)), int(p.get("limit", 200))
            return {"items": items[off:off + lim], "total": total}
        if key == "accounts_receivable":
            sn = p["order_sn"]
            if sn in self.fail_extra:
                raise ERPValidationError("mock extra failure")
            if sn in self.fail_ar:
                raise ERPValidationError("mock ar failure")
            rows = self.receivables.get(sn, [])
            return {"items": rows, "total": len(rows)}
        if key == "exchange_rates_history":
            sn = p["order_sn"]
            row = self.history.get(sn)
            return {"items": [row] if row else [], "total": 1 if row else 0}
        if key == "sales_returns":
            rows = self.returns.get(str(p.get("order_id")), [])
            return {"items": rows, "total": len(rows)}
        if key == "sales_report":
            return self.report
        if key == "exchange_rates":
            return self.rates
        if key == "commercial_invoices":
            if "source_resource" in p:
                oid = str(p.get("source_id"))
                if oid in self.fail_invoice:
                    raise ERPValidationError("mock invoice failure")
                rows = self.invoices_by_order.get(oid, [])
                return {"items": rows, "total": len(rows)}
            return {"items": [], "total": self.invoices.get(p.get("status"))}
        if key == "accounts_payable":
            sn = p["order_sn"]
            rows = self.payables.get(sn, [])
            return {"items": rows, "total": len(rows)}
        raise AssertionError(f"unexpected contract: {key}")


def _erp_order(sn, *, gross=10000, refund=0, fee=100, cogs=700, status="已完成", refund_status="无", skus=("SKU-A",), oid=None, with_econ=True):
    order = {
        "id": oid if oid is not None else abs(hash(sn)) % 100000,
        "order_sn": sn,
        "order_time": "2025-12-05 10:00:00",
        "currency": "USD",
        "status_text": status,
        "payment_status": "已支付",
        "refund_status": refund_status,
        "item_list": [{"sku": s, "quantity": 1} for s in skus],
    }
    if with_econ:
        order["economics"] = {
            "order_sn": sn, "gross_cents": gross, "refund_cents": refund, "fee_cents": fee,
            "settlement_cents": gross - fee - refund, "cogs_cny_cents": cogs, "fx_cny_per_usd": 7.0,
        }
    return order


def _erp_ar(rid, sn, due="100.00", ev="mismatch", paid=None, bal=None):
    return {
        "id": rid, "order_sn": sn, "currency": "USD", "ordered_amount": due, "due_amount": due,
        "recorded_paid": paid, "reversed_amount": None, "balance": bal, "evidence_status": ev,
        "voucher_ids": [rid], "order_status": "已完成", "source_resource": "sales-orders",
    }


def test_build_erp_inputs_queries_and_truncation():
    orders = [
        _erp_order("SO-1", oid=11),
        _erp_order("SO-2", oid=12, refund=4000, fee=0, cogs=0, status="已退款", refund_status="已退款"),
        _erp_order("SO-3", oid=13, skus=("SKU-B",)),
    ]
    erp = FakeERP(
        orders=orders,
        receivables={"SO-1": [_erp_ar(1, "SO-1")], "SO-2": [_erp_ar(2, "SO-2", "40.00")], "EXT-1": [_erp_ar(9, "EXT-1", "30.00")]},
        history={"SO-1": {"order_sn": "SO-1", "date": "2025-12-05", "base_currency": "USD", "quote_currency": "CNY", "rate": "7.0", "source": "order_economics", "evidence_status": "matched"}},
        returns={"12": [{"return_no": "RMA-1", "state": "refunded", "refund_amount": "40.00", "refund_view": {"actual": {"amount": "40.00"}, "evidence_status": "matched"}}]},
    )
    inputs = build_erp_finance_inputs(
        erp, sku="SKU-A", date_from="2025-12-01", date_to="2025-12-07",
        max_orders=50, extra_order_sns=("EXT-1", "SO-1"),
    )
    assert [o["order_sn"] for o in inputs.orders] == ["SO-1", "SO-2"]
    assert inputs.evidence["orders_total"] == 2 and inputs.evidence["orders_truncated"] is False
    assert inputs.evidence["order_filter"]["q"] == "SKU-A" and inputs.evidence["order_filter"]["field"] == "sku"
    # 订单查询参数：q + field=sku + date_from/date_to + limit/offset
    first_call = erp.calls[0]
    assert first_call[0] == "sales_orders"
    assert first_call[1] == {"date_from": "2025-12-01", "date_to": "2025-12-07", "q": "SKU-A", "field": "sku", "limit": 50, "offset": 0}
    # 应收逐单 + 历史汇率仅对有 economics 的订单 + 退款单查退货
    assert erp.calls.count(("accounts_receivable", {"order_sn": "SO-1", "limit": 10})) == 1
    # 发票按订单 ID 逐单查询（source_resource=sales-orders + source_id）
    assert erp.calls.count(("commercial_invoices", {
        "source_resource": "sales-orders", "source_id": 11, "limit": 20,
    })) == 1
    assert any(k == "exchange_rates_history" and p == {"order_sn": "SO-1", "limit": 1} for k, p in erp.calls)
    assert any(k == "sales_returns" and p == {"order_id": 12, "limit": 20} for k, p in erp.calls)
    assert any(k == "sales_report" and p == {"kind": "profit", "date_from": "2025-12-01", "date_to": "2025-12-07", "sku": "SKU-A"} for k, p in erp.calls)
    # 额外单号只查不在订单集合内的
    assert any(k == "accounts_receivable" and p == {"order_sn": "EXT-1", "limit": 10} for k, p in erp.calls)
    assert [x["order_sn"] for x in inputs.extra_receivables] == ["EXT-1"]
    assert inputs.evidence["invoice_status_totals"] == {"draft": 1, "confirmed": 2, "void": 3}
    assert inputs.report_profit and inputs.report_error is None
    assert len(inputs.fx_history) == 1  # 仅 SO-1 有历史汇率证据；SO-2 取不到 → 不写入，由规则判定
    assert "12" in inputs.returns_by_order_id
    assert inputs.params_key == "erp|sku-a|2025-12-01|2025-12-07"

    # 截断：total=2, max_orders=1 → 只取 1 单并标注
    truncated = build_erp_finance_inputs(erp, sku="SKU-A", date_from="2025-12-01", date_to="2025-12-07", max_orders=1)
    assert len(truncated.orders) == 1 and truncated.evidence["orders_truncated"] is True
    assert truncated.evidence["orders_total"] == 2 and "truncation_note" in truncated.evidence

    with pytest.raises(ValueError):
        build_erp_finance_inputs(erp, sku="SKU-A", date_from="2025-12-08", date_to="2025-12-01")


def test_build_erp_inputs_records_partial_errors_and_no_report():
    orders = [_erp_order("SO-1", oid=11), _erp_order("SO-2", oid=12)]
    erp = FakeERP(orders=orders, fail_ar={"SO-2"}, fail_extra={"EXT-X"})

    class ReportFailERP(FakeERP):
        def query_raw(self, key, params=None):
            if key == "sales_report":
                raise ERPValidationError("report down")
            return super().query_raw(key, params)

    fail_erp = ReportFailERP(
        orders=orders,
        receivables={"SO-1": [_erp_ar(1, "SO-1", ev="mismatch", paid=None, bal=None)]},
        fail_ar={"SO-2"}, fail_extra={"EXT-X"},
    )
    inputs = build_erp_finance_inputs(
        fail_erp, sku="SKU-A", date_from="2025-12-01", date_to="2025-12-07",
        max_orders=10, extra_order_sns=("EXT-X",),
    )
    assert "SO-2" in inputs.receivable_errors and inputs.receivables.get("SO-2") is None
    assert "EXT-X" in inputs.evidence["extra_receivable_errors"]
    assert inputs.report_profit is None and inputs.report_error and "report down" in inputs.report_error
    # 查询失败不伪造为「无应收记录」
    agent = FinanceAgent()
    ra = agent.reconcile(inputs, save=False)
    pending_orders = {p.order_sn: p for p in ra.result.pending_evidence}
    assert "SO-2" in pending_orders and pending_orders["SO-2"].classification == "pending_evidence"
    assert len(ra.result.unmatched_expected) == 0


def test_build_erp_inputs_matches_invoices_and_records_invoice_errors():
    orders = [_erp_order("SO-1", oid=11, gross=10000), _erp_order("SO-2", oid=12, gross=5000)]
    erp = FakeERP(
        orders=orders,
        receivables={"SO-1": [_erp_ar(1, "SO-1", "100.00")], "SO-2": [_erp_ar(2, "SO-2", "50.00")]},
        invoices_by_order={
            "11": [{
                "id": 811, "invoice_no": "CI-1", "source_resource": "sales-orders", "source_id": 11,
                "currency": "USD", "amount": "100.00", "status": "confirmed",
            }],
        },
        fail_invoice={"12"},
    )
    inputs = build_erp_finance_inputs(
        erp, sku="SKU-A", date_from="2025-12-01", date_to="2025-12-07", max_orders=10,
    )
    assert inputs.evidence["invoice_queried_orders"] == 2
    assert inputs.evidence["invoice_orders_with_records"] == 1
    assert "12" in inputs.evidence["invoice_errors"]
    ra = FinanceAgent().reconcile(inputs, save=False)
    rows = {r.order_sn: r for r in ra.result.invoice_checks}
    assert rows["SO-1"].check_status == "matched" and rows["SO-1"].valid_invoice_no == "CI-1"
    # 查询失败 → 待补证据，不误判为「未登记发票」
    assert rows["SO-2"].check_status == "pending_evidence" and "mock invoice failure" in rows["SO-2"].note
    assert ra.evidence["invoice_status_counts"] == {"matched": 1, "pending_evidence": 1}


def test_profit_evidence_flags_multi_sku_orders(tmp_path):
    inputs = build_demo_finance_inputs()
    orders = list(inputs.orders)
    first = dict(orders[0])
    first["item_list"] = [{"sku": "SKU-A", "quantity": 1}, {"sku": "SKU-B", "quantity": 2}]
    orders[0] = first
    pa = _agent(tmp_path).analyze_profit(replace(inputs, orders=tuple(orders)), save=False)
    assert pa.evidence["multi_sku_orders"] == ["SO-DEMO-0001"]
    assert "未按 SKU 拆分" in pa.evidence["multi_sku_note"]


def test_query_payable_preview():
    class PayableERP:
        def query_raw(self, key, params=None):
            assert key == "accounts_payable" and params == {"order_sn": "PO-1", "limit": 10}
            return {"items": [{"id": 1, "order_sn": "PO-1", "due_amount": "100.00", "order_status": "已作废"}], "total": 1}

    preview = query_payable_preview(PayableERP(), "PO-1")
    assert preview["order_sn"] == "PO-1" and preview["total"] == 1
    assert preview["items"][0]["order_status"] == "已作废"
    assert any("不得计入已确认应付" in n for n in preview["notes"])
    with pytest.raises(ValueError):
        query_payable_preview(PayableERP(), "  ")
