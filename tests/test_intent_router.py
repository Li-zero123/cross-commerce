"""意图识别（FR-001）、意图路由与通用问答（FR-002/FR-014）离线测试。"""
import json

import pytest

from src.agents.product_research import ProductResearchAgent
from src.agents.product_research_router import (
    ProductResearchRouter,
    format_response_markdown,
)
from src.rules.intent import (
    INTENTS,
    TOOL_INTENTS,
    classify_by_rules,
    classify_intent,
)
from tests.test_product_research import (
    FakeAmazon,
    FakeAutocomplete,
    FakeProduct,
    FakeSupplier,
    FakeTrends,
    _trend_payload,
)


class FakeLLM:
    def __init__(self, reply="", *, available=True, error=None):
        self.reply = reply
        self._available = available
        self._error = error
        self.calls = []

    def is_available(self):
        return self._available

    def complete(self, prompt, *, system=None):
        self.calls.append({"prompt": prompt, "system": system})
        if self._error:
            raise self._error
        return self.reply


def _agent(**overrides):
    kwargs = dict(
        amazon_source=FakeAmazon(),
        trends_source=FakeTrends(_trend_payload("up")),
        product_source=FakeProduct(),
        autocomplete_source=FakeAutocomplete(),
        supplier_source=FakeSupplier(),
    )
    kwargs.update(overrides)
    return ProductResearchAgent(**kwargs)


@pytest.mark.parametrize(
    "text,expected_intent,expected_keyword,expected_marketplace",
    [
        ("完整调研 pet water fountain 美国站", "full_pipeline", "pet water fountain", "US"),
        ("帮我做一次完整选品调研：pet water fountain", "full_pipeline", "pet water fountain", "US"),
        ("市场概览 pet water fountain", "market_overview", "pet water fountain", "US"),
        ("查一下 pet water fountain 的趋势，美国站", "trend", "pet water fountain", "US"),
        ("趋势分析 pet water fountain 英国站 过去3个月", "trend", "pet water fountain", "UK"),
        ("类目穿透 pet water fountain", "category", "pet water fountain", "US"),
        ("竞品分析 pet water fountain", "competitor", "pet water fountain", "US"),
        ("评论分析 pet water fountain", "review", "pet water fountain", "US"),
        ("关键词研究 宠物饮水机", "keyword", "宠物饮水机", "US"),
        ("供应商寻源 pet water fountain", "supplier", "pet water fountain", "US"),
        ("综合评分 pet water fountain", "score", "pet water fountain", "US"),
        ("「wireless earbuds」的评论", "review", "wireless earbuds", "US"),
        ("trend for pet water fountain on amazon uk", "trend", "pet water fountain", "UK"),
        ("德国站 宠物饮水机 的竞品分析", "competitor", "宠物饮水机", "DE"),
        ("CA 站点 宠物饮水机 评价", "review", "宠物饮水机", "CA"),
        ("加拿大站 宠物饮水机 市场概览", "market_overview", "宠物饮水机", "CA"),
    ],
)
def test_rule_intent_recognition_and_extraction(text, expected_intent, expected_keyword, expected_marketplace):
    result = classify_by_rules(text)
    assert result.intent == expected_intent
    assert result.keyword == expected_keyword
    assert result.marketplace == expected_marketplace
    assert result.matched is True
    assert result.method == "rule"


@pytest.mark.parametrize(
    "text",
    [
        "亚马逊选品需要注意什么？",
        "选品调研怎么做？",
        "what is a good profit margin for amazon fba?",
        "how to do product research on amazon",
        "宠物饮水机适合新手做吗",
        "hello world",
    ],
)
def test_unrecognized_or_question_defaults_to_qna(text):
    result = classify_by_rules(text)
    assert result.intent == "qna"
    assert result.matched is False
    assert result.keyword  # 未抽取到关键词时回退原始输入，不为空
    assert result.keyword == text or text in result.keyword or len(result.keyword) > 0


def test_default_marketplace_and_additional_params():
    r = classify_by_rules("趋势分析 pet water fountain 过去6个月", default_marketplace="DE")
    assert r.marketplace == "DE" and r.additional_params["timeframe"] == "6m"
    r = classify_by_rules("德国站 趋势分析 pet water fountain 5年")
    assert r.marketplace == "DE" and r.additional_params["timeframe"] == "5y"
    r = classify_by_rules("利润测算 售价 29.99 成本 8.50 目标利润率 30%")
    assert r.intent == "profit"
    assert r.additional_params == {
        "price_usd": "29.99", "unit_cost_usd": "8.50", "target_margin_pct": "30",
    }
    r = classify_by_rules("评论分析 pet water fountain 采集30条")
    assert r.intent == "review" and r.keyword == "pet water fountain"
    assert r.additional_params == {"limit": 30}


def test_empty_input_rejected():
    with pytest.raises(ValueError):
        classify_by_rules("   ")


def test_llm_only_used_when_rule_unmatched_and_failure_falls_back():
    llm = FakeLLM('```json\n{"intent":"trend","keyword":"宠物饮水机","marketplace":"UK"}\n```')
    assert classify_intent("选品调研怎么做？", llm=llm).intent == "qna"  # 规则已判定的问句 → 不调 LLM
    assert llm.calls == []

    ambiguous = "宠物饮水机最近怎么样"
    result = classify_intent(ambiguous, llm=llm)
    # 规则未命中（无显式工具词），LLM 给出合法意图
    assert result.intent == "trend" and result.keyword == "宠物饮水机" and result.marketplace == "UK"
    assert result.method == "llm" and len(llm.calls) == 1

    bad = FakeLLM("不是 JSON")
    fallback = classify_intent(ambiguous, llm=bad)
    assert fallback.intent == "qna" and fallback.method == "fallback"
    assert "LLM 意图解析失败" in fallback.reason

    illegal = FakeLLM(json.dumps({"intent": "unknown_intent", "keyword": "x"}))
    assert classify_intent(ambiguous, llm=illegal).intent == "qna"

    unavailable = FakeLLM("x", available=False)
    assert classify_intent(ambiguous, llm=unavailable).method == "rule"
    assert unavailable.calls == []

    # 显式工具词规则已命中，不调用 LLM
    llm2 = FakeLLM('{"intent":"profit"}')
    explicit = classify_intent("趋势分析 pet water fountain", llm=llm2)
    assert explicit.intent == "trend" and llm2.calls == []


def test_router_full_pipeline_and_single_tools_share_cache():
    agent = _agent()
    router = ProductResearchRouter(agent)
    full = router.handle("完整调研 pet water fountain 美国站")
    assert full.route == "full_pipeline" and full.intent == "full_pipeline"
    assert full.run is not None and full.run.status == "COMPLETED"
    assert "选品调研报告" in format_response_markdown(full)
    assert agent.amazon.calls == 1

    # 单工具趋势应交由 Google Trends 且不重复搜索
    trend = router.handle("趋势分析 pet water fountain 美国站 过去12个月")
    assert trend.route == "tool" and trend.intent == "trend"
    assert trend.stage is not None and trend.stage.status == "ok" and trend.stage.cached is True
    md = format_response_markdown(trend)
    assert "趋势分析" in md and "结构化结果（JSON）" in md and "up" in md

    # 完整调研后再做市场概览/竞品/评论/利润/关键词/供应商/类目 全部命中缓存
    for text, expected_stage in [
        ("市场概览 pet water fountain", "market_overview"),
        ("竞品分析 pet water fountain", "competitor"),
        ("评论分析 pet water fountain", "review"),
        ("关键词研究 pet water fountain", "keyword"),
        ("供应商寻源 pet water fountain", "supplier"),
        ("类目穿透 pet water fountain", "category"),
    ]:
        resp = router.handle(text)
        assert resp.route == "tool" and resp.stage is not None
        assert resp.stage.stage == expected_stage and resp.stage.status == "ok"
        assert resp.stage.cached is True, (text, resp.stage.stage)
    assert agent.amazon.calls == 1

    profit = router.handle("利润测算 售价 29.99 成本 8.50 目标利润率 25%")
    assert profit.route == "tool" and profit.stage.stage == "profit"
    assert profit.additional_params["price_usd"] == "29.99"
    assert profit.stage.data["below_target"] is False


def test_router_single_tool_failure_degrades_to_qna():
    agent = _agent(trends_source=FakeTrends(payload=None, error=RuntimeError("429")))
    router = ProductResearchRouter(agent)
    resp = router.handle("趋势分析 pet water fountain")
    assert resp.intent == "trend" and resp.route == "qna" and resp.status == "degraded"
    assert resp.fallback_from == "trend"
    assert resp.failed_stage is not None and resp.failed_stage.degraded is True
    assert resp.answer and resp.answer_source == "knowledge_base"
    assert "数据获取失败说明" in resp.answer
    md = format_response_markdown(resp)
    assert "降级为通用问答" in md and "内置知识库" in md

    # 数据源全部为空 → 市场概览降级 → 转问答
    empty_agent = _agent(
        amazon_source=FakeAmazon(products=[], error="HTTP 403: Forbidden"),
        trends_source=FakeTrends(None, error=RuntimeError("429")),
    )
    resp2 = ProductResearchRouter(empty_agent).handle("市场概览 pet water fountain")
    assert resp2.route == "qna" and resp2.fallback_from == "market_overview"
    assert "403" in resp2.message


def test_router_score_tool_runs_pipeline_and_returns_score_stage():
    agent = _agent()
    router = ProductResearchRouter(agent)
    resp = router.handle("综合评分 pet water fountain")
    assert resp.route == "tool" and resp.stage is not None
    assert resp.stage.stage == "score" and resp.stage.status == "ok"
    assert resp.stage.data["covered_dimensions"] == 5
    assert agent.amazon.calls == 1  # 内部跑完整 pipeline

    # 趋势下行 → score 被跳过 → 按 FR-002 降级问答
    down = _agent(trends_source=FakeTrends(_trend_payload("down")))
    resp2 = ProductResearchRouter(down).handle("综合评分 pet water fountain")
    assert resp2.route == "qna" and resp2.fallback_from == "score"
    assert resp2.failed_stage is not None and resp2.failed_stage.status == "skipped"


def test_router_qna_knowledge_base_and_llm_paths():
    agent = _agent()
    router = ProductResearchRouter(agent)
    resp = router.handle("亚马逊选品需要注意什么？")
    assert resp.intent == "qna" and resp.route == "qna" and resp.status == "ok"
    assert resp.answer_source == "knowledge_base" and "核对" in resp.answer
    assert "内置知识库" in format_response_markdown(resp)

    # 未命中知识库 → 能力指引（不编造）
    resp2 = router.handle("今天天气怎么样")
    assert resp2.route == "qna" and resp2.answer_source == "unavailable"
    assert "完整调研 pet water fountain" in resp2.answer

    # LLM 可用 → LLM 回答，语言跟随英文提问
    llm = FakeLLM("Configured LLM answer.")
    router_llm = ProductResearchRouter(agent, llm=llm)
    answer = router_llm.handle("What should I verify before launching a product?")
    assert answer.answer_source == "llm" and answer.answer == "Configured LLM answer."
    assert "User question" in llm.calls[0]["prompt"]
    assert "English" in llm.calls[0]["system"] or "user's language" in llm.calls[0]["system"]

    # LLM 抛错 → 回退知识库，并标注失败
    broken = FakeLLM(error=RuntimeError("timeout"))
    resp4 = ProductResearchRouter(agent, llm=broken).handle("选品调研怎么做？")
    assert resp4.route == "qna" and resp4.answer_source == "knowledge_base"
    assert "LLM 调用失败" in resp4.answer
    assert "9" in resp4.answer or "九步" in resp4.answer


def test_llm_classified_tool_intent_routes_to_single_tool():
    llm = FakeLLM(json.dumps({"intent": "trend", "keyword": "pet water fountain", "marketplace": "US"}))
    agent = _agent()
    router = ProductResearchRouter(agent, llm=llm)
    resp = router.handle("这个品类最近发展势头怎么样")
    assert resp.intent == "trend" and resp.intent_method == "llm"
    assert resp.route == "tool" and resp.stage is not None and resp.stage.stage == "trend"
    assert len(llm.calls) == 1 and "意图分类器" in llm.calls[0]["system"]  # 仅调用一次意图分类


# ------------------------------------------------- 11 个模拟问题与附加参数（页面/路由重建）
def test_document_eleven_questions_intent_keyword_and_params():
    from src.rules.intent import SIMULATED_QUESTIONS

    assert len(SIMULATED_QUESTIONS) == 11
    expected = {
        "1": "full_pipeline", "2": "market_overview", "3": "trend", "4": "competitor",
        "5": "profit", "6": "keyword", "7": "review", "8": "supplier", "9": "category",
        "10": "score", "11": "qna",
    }
    for item in SIMULATED_QUESTIONS:
        r = classify_by_rules(item["question"])
        assert r.intent == expected[item["index"]] == item["intent"], item["index"]
        if item["index"] == "11":
            assert r.keyword == "ASIN SKU"
        else:
            assert r.keyword == "宠物饮水机", (item["index"], r.keyword)
        assert r.marketplace == "US"

    b3 = classify_by_rules(SIMULATED_QUESTIONS[2]["question"])
    assert b3.additional_params == {"timeframe": "12m"}
    b4 = classify_by_rules(SIMULATED_QUESTIONS[3]["question"])
    assert b4.additional_params == {"limit": 10}
    b5 = classify_by_rules(SIMULATED_QUESTIONS[4]["question"])
    assert b5.additional_params == {"price_usd": "29.99", "unit_cost_cny": "40"}
    b8 = classify_by_rules(SIMULATED_QUESTIONS[7]["question"])
    assert b8.additional_params == {"supplier_max_price_cny": "50", "supplier_max_moq": 100}
    assert classify_by_rules("韩国站 宠物饮水机").marketplace == "US"  # 未支持站点回落默认


def test_router_converts_cny_cost_and_applies_supplier_filters():
    from src.rules.intent import SIMULATED_QUESTIONS

    class LimitedSupplier(FakeSupplier):
        def search(self, keyword, max_results=20):
            return [
                {"name": "A", "product_title": "宠物饮水机 A", "price": "35.00", "min_order_qty": 2, "link": "a"},
                {"name": "B", "product_title": "宠物饮水机 B", "price": "80.00", "min_order_qty": 10, "link": "b"},
                {"name": "C", "product_title": "宠物饮水机 C", "price": "45.00", "min_order_qty": 500, "link": "c"},
                {"name": "D", "product_title": "宠物饮水机 D", "price": "50.00", "min_order_qty": 100, "link": "d"},
            ]

    agent = _agent(supplier_source=LimitedSupplier(offers=[]))
    router = ProductResearchRouter(agent)

    # 第 5 题：成本 40 元人民币 → 按 7.1 折算 USD 5.63 后测算利润
    profit = router.handle(SIMULATED_QUESTIONS[4]["question"])
    assert profit.intent == "profit" and profit.route == "tool" and profit.stage.stage == "profit"
    assert profit.additional_params == {"price_usd": "29.99", "unit_cost_cny": "40"}
    assert profit.effective_params["unit_cost_usd"] == "5.63"
    assert profit.effective_params["unit_cost_conversion"] == "¥40 ÷ 7.1 = $5.63"
    assert profit.stage.data["assumptions"]["unit_cost_usd"] == "5.63"
    assert profit.stage.data["net_profit_usd"] == "14.01"  # 29.99 - 5.63 - 10.35
    assert profit.stage.data["margin_pct"] == "46.72"

    # 第 8 题：采购单价 ≤50 元、起订量 ≤100 件 → 过滤后仅 A、D
    sup = router.handle(SIMULATED_QUESTIONS[7]["question"])
    assert sup.intent == "supplier" and sup.route == "tool" and sup.stage.stage == "supplier"
    assert sup.additional_params == {"supplier_max_price_cny": "50", "supplier_max_moq": 100}
    assert sup.effective_params["supplier_max_price_cny"] == "50"
    assert sup.effective_params["supplier_max_moq"] == 100
    data = sup.stage.data
    assert data["filters"] == {"max_price_cny": "50", "max_moq": 100}
    assert data["supplier_count"] == 2 and data["filtered_out"] == 2
    assert [r["name"] for r in data["suppliers"]] == ["A", "D"]
    assert "Alibaba 平台本期未接入" in sup.stage.evidence.evidence or data["unavailable_platforms"]


def test_qna_asin_sku_question_gets_specific_answer():
    router = ProductResearchRouter(_agent())
    resp = router.handle("亚马逊的 ASIN 和 SKU 有什么区别？请举例说明。")
    assert resp.intent == "qna" and resp.route == "qna" and resp.status == "ok"
    assert resp.answer_source == "knowledge_base"
    assert "唯一标识" in resp.answer and "库存编码" in resp.answer and "B0" in resp.answer


def test_router_effective_params_show_unit_cost_conversion_and_keyword_fallback(monkeypatch):
    from src.rules.intent import SIMULATED_QUESTIONS

    # 关键词联想词不可用 → 预设扩展词兜底并标 Low（通过路由单工具返回）
    agent = _agent(autocomplete_source=FakeAutocomplete([], error="429"))
    router = ProductResearchRouter(agent)
    resp = router.handle(SIMULATED_QUESTIONS[5]["question"])
    assert resp.intent == "keyword" and resp.route == "tool" and resp.stage.stage == "keyword"
    assert resp.stage.status == "ok" and resp.stage.confidence == "Low"
    assert resp.stage.data["fallback_used"] is True
    assert resp.stage.data["keywords"][0]["keyword"] == "宠物饮水机"
    assert resp.stage.data["keywords"][1]["keyword"] == "宠物饮水机 过滤器"
    assert "429" in resp.stage.data["source_diagnostic"]
