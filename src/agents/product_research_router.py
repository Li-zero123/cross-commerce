"""选品意图路由与通用问答（FR-001 / FR-002 / FR-014）。

- 意图识别结果 → 完整 Pipeline / 单工具查询 / 通用问答；
- 单工具失败或无对应工具 → 降级为通用问答（FR-002），并保留失败阶段诊断；
- 通用问答：配置了可用 LLM 时由 LLM 回答（OpenAI 兼容 / Anthropic），否则/失败时使用内置知识库
  确定性回答并明确标注来源，不编造实时数据；回复语言跟随用户输入；
- format_response_markdown() 供 CLI 输出 Markdown，Web 页面使用同一 RoutedResponse 结构渲染。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from src.agents.product_research import ProductResearchAgent, ResearchRequest, ResearchRun
from src.rules.intent import (
    INTENT_DESCRIPTIONS,
    INTENT_EXAMPLES,
    INTENT_LABELS,
    TOOL_INTENTS,
    IntentResult,
    classify_intent,
)
from src.rules.product_research import STAGE_LABELS, StageResult

ANSWER_SOURCE_LABELS: dict[str, str] = {
    "llm": "LLM 生成",
    "knowledge_base": "内置知识库（确定性降级回答）",
    "unavailable": "LLM 未配置且未命中知识库（能力指引）",
}
ROUTE_LABELS: dict[str, str] = {
    "full_pipeline": "完整九步调研 Pipeline",
    "tool": "单工具查询",
    "qna": "通用问答",
}


@dataclass(frozen=True)
class RoutedResponse:
    raw_input: str
    intent: str
    intent_label: str
    keyword: str
    marketplace: str
    additional_params: dict[str, Any] = field(default_factory=dict)
    intent_method: str = "rule"
    intent_reason: str = ""
    route: str = "qna"  # full_pipeline | tool | qna
    status: str = "ok"  # ok | degraded（单工具/完整调研失败降级）
    run: ResearchRun | None = None
    stage: StageResult | None = None
    failed_stage: StageResult | None = None
    answer: str | None = None
    answer_source: str | None = None
    fallback_from: str | None = None
    message: str = ""

    @property
    def route_label(self) -> str:
        return ROUTE_LABELS.get(self.route, self.route)

    @property
    def answer_source_label(self) -> str:
        return ANSWER_SOURCE_LABELS.get(self.answer_source or "", self.answer_source or "")


# ------------------------------------------------------------------ 通用问答知识库（LLM 不可用/失败时降级）
_QA_ENTRIES: tuple[dict[str, str], ...] = (
    {
        "id": "process",
        "zh_pattern": r"选品流程|九步|怎么选品|如何选品|怎么做选品|怎么调研|如何调研|选品调研.{0,6}(流程|步骤|做|怎么|如何)|流程是什么|步骤是什么|九步流程",
        "en_pattern": r"nine steps|9 steps|selection process|research process|how to (do )?(product |market )?research",
        "zh": (
            "选品调研固定九步：市场概览 → 趋势分析 → 类目穿透 → 竞品分析 → 评论分析 → 关键词研究 → "
            "利润测算 → 供应商寻源 → 综合评分。趋势判定为下行、或利润率低于目标（默认 25%）时会提前终止后续阶段。"
            "每一步都会标注来源、证据、置信度与数据更新时间；数据源失败时显式降级，不编造数据。"
            "可直接输入示例：「完整调研 pet water fountain 美国站」。"
        ),
        "en": (
            "The workflow has nine fixed stages: market overview → trend → category → competitor → "
            "review → keyword → profit → supplier sourcing → composite score. It stops early when the "
            "trend is down or profit margin falls below the target (25% by default). Every stage reports "
            "source, evidence, confidence and update time; unavailable sources degrade explicitly rather "
            "than inventing data. Example: \"full research pet water fountain US\"."
        ),
    },
    {
        "id": "precautions",
        "zh_pattern": r"注意|避坑|风险|建议|值不值得|能不能做|能做吗|靠谱|保证|稳赚|包赚",
        "en_pattern": r"watch out|precaution|risk|advice|guarantee|safe to (sell|invest)",
        "zh": (
            "选品时建议重点核对：① 搜索结果只是样本，不等于完整市场容量；② 趋势是相对热度，不等于销售额；"
            "③ 利润测算基于假设售价/成本与内置规则表（佣金、FBA 档位、头程、关税），决策前需用真实尺寸重量、"
            "物流报价与有效采购报价复算；④ 1688 报价只是线索，需验证资质、样品、交期与知识产权；"
            "⑤ 综合评分用于横向比较，不能保证实际销量或利润；⑥ 缺失数据会在报告「待补数据清单」列出，不要当作 0。"
        ),
        "en": (
            "Key checks: search results are a sample, not the whole market; trend index is relative "
            "interest, not sales; profit relies on assumed price/cost and a built-in fee table (commission, "
            "FBA tier, freight, tariff) and must be re-checked with real dimensions, logistics quotes and "
            "valid supplier quotes; 1688 listings are leads only (verify qualification, samples, lead time, "
            "IP); the composite score is for comparison and cannot guarantee sales or profit; missing data "
            "is listed explicitly and never treated as zero."
        ),
    },
    {
        "id": "profit",
        "zh_pattern": r"利润|毛利|净利|佣金|fba费用|fba.{0,4}费|配送费|仓储费|关税|头程|定价|售价.{0,4}怎么",
        "en_pattern": r"profit|margin|commission|fba fee|fulfillment fee|storage fee|tariff|pricing",
        "zh": (
            "利润测算口径（内置可配置规则表，非平台实时费率）：佣金默认 15%、最低 $0.30；FBA 配送费按尺寸档位"
            "（小号标准 $3.22 / 大号标准 $4.88 / 大件 $9.50）；另计头程运费、关税与仓储费；"
            "利润率 = 净利润 / 售价 × 100%，低于目标利润率（默认 25%）会提前终止并建议调价或放弃。"
            "可直接输入：「利润测算 售价 29.99 成本 8.50 目标利润率 25%」。"
        ),
        "en": (
            "Profit model (built-in configurable table, not live Amazon rates): referral fee 15% with "
            "$0.30 minimum; FBA fulfillment by size tier (small standard $3.22 / large standard $4.88 / "
            "oversize $9.50); freight, tariff and storage are added; margin = net profit / price × 100%. "
            "Below the target margin (25% default) the pipeline stops early. Example prompt: "
            "\"profit 售价 29.99 成本 8.50 目标利润率 25%\"."
        ),
    },
    {
        "id": "trend",
        "zh_pattern": r"趋势|谷歌趋势|google\s*trends|季节性|淡季|旺季|下滑|下降|峰值",
        "en_pattern": r"trend|google trends|seasonal|peak month|declining",
        "zh": (
            "趋势分析来自 Google Trends 的相对热度指数（不等同于销售额）：取前后半段均值比较，"
            "后段 > 前段 1.1 倍判上升、< 0.9 倍判下降，否则平稳，并给出变化率与峰值月份。"
            "判定为下行会提前终止后续调研；数据不可获取时返回 stable + Low 置信度并注明原因，"
            "这表示「证据不足」，不是「已证实稳定」。"
        ),
        "en": (
            "Trend uses Google Trends relative interest (not sales): the later half average is compared "
            "with the earlier half — above 1.1× is up, below 0.9× is down, otherwise stable — plus growth "
            "and peak months. Down triggers early termination. When data is unavailable it returns stable "
            "with Low confidence and a reason, meaning 'insufficient evidence', not confirmed stability."
        ),
    },
    {
        "id": "keyword",
        "zh_pattern": r"关键词|搜索词|搜索量|长尾|竞争度|cpc|联想词|autocomplete",
        "en_pattern": r"keyword|search volume|cpc|long.tail|autocomplete",
        "zh": (
            "关键词研究来自 Amazon 搜索建议（Autocomplete），去重后分为核心词/长尾词/低竞争词。"
            "竞争度按词长启发式估算（词数 ≥5 低、≥3 中、其余高），搜索量与建议 CPC 为估算值而非平台真实数据；"
            "ad 预算或需求验证前请用广告平台或关键词工具复核。联想词不可获取时显式降级，不使用预设词替代。"
        ),
        "en": (
            "Keyword research uses Amazon Autocomplete suggestions, deduplicated and grouped into core / "
            "long-tail / low-competition. Competition is a word-count heuristic (≥5 low, ≥3 medium, else "
            "high); search volume and suggested CPC are estimates, not platform data. Verify with ads or "
            "keyword tools before budgeting. If suggestions are unavailable the stage degrades explicitly."
        ),
    },
    {
        "id": "review",
        "zh_pattern": r"评论|评价|差评|痛点|卖点|情感|星级|好评|退货原因",
        "en_pattern": r"review|sentiment|rating distribution|pain point|star rating",
        "zh": (
            "评论分析读取抽样商品详情页的星级分布（1–5 星百分比，按评论数加权）与 Amazon「Customers say」"
            "摘要，情感比例为星级代理（4–5 星正面、3 星中性、1–2 星负面），卖点/痛点与改进建议来自关键词词典匹配。"
            "原始逐条评论需要登录，未抓取也不绕过反爬；未命中词典不代表不存在问题，小样本结论置信度较低。"
        ),
        "en": (
            "Review analysis uses star distribution from sampled product pages (1–5 stars, weighted by "
            "review count) and Amazon 'Customers say' summaries; sentiment is a star proxy (4–5 positive, "
            "3 neutral, 1–2 negative); pros/pains and improvements come from keyword lexicon matching. "
            "Raw individual reviews require login and are not scraped. No lexicon hit means 'not detected', "
            "not 'no issue'; conclusions from small samples have low confidence."
        ),
    },
    {
        "id": "supplier",
        "zh_pattern": r"供应商|1688|货源|起订量|moq|回头率|找工厂|阿里",
        "en_pattern": r"supplier|1688|moq|wholesale|sourcing|factory",
        "zh": (
            "供应商寻源抓取 1688 频道页公开报价，按价格升序展示，字段含报价、起订量、回头率、已售与商品链接；"
            "频道页不提供店铺评分、营收与联系方式，这些字段统一为 null 不编造。候选清单只是询价线索，"
            "不代表资质、样品、质量、交期或知识产权审核通过。"
        ),
        "en": (
            "Supplier sourcing reads public 1688 channel-page quotes, sorted ascending by price, with MOQ, "
            "repurchase rate, sales text and product links. Shop ratings, revenue and contact details are "
            "not available on the channel page and are left null rather than invented. Listings are leads "
            "only and do not imply verified qualification, samples, quality, lead time or IP clearance."
        ),
    },
    {
        "id": "score",
        "zh_pattern": r"评分|打分|权重|等级|几分|多少分|推荐动作|建议进入|谨慎|放弃|综合分",
        "en_pattern": r"score|weight|grade|rating scale|go or no.go",
        "zh": (
            "综合评分五维权重：市场需求 30%、趋势 15%、竞争 25%、利润 20%、供应链 10%；"
            "总分 ≥80 为 A（强烈推荐/建议进入），≥65 为 B（推荐），≥50 为 C（谨慎评估），<50 为 D（建议放弃）。"
            "缺失维度会排除分母并标注覆盖度，不按 0 分计；评分用于横向比较，不保证实际收益。"
        ),
        "en": (
            "The composite score weights five dimensions: demand 30%, trend 15%, competition 25%, profit "
            "20%, supply 10%. Total ≥80 = A (strong go), ≥65 = B (go), ≥50 = C (caution), <50 = D (abandon). "
            "Missing dimensions are excluded from the denominator with coverage noted, never scored as zero. "
            "It supports comparison and does not guarantee returns."
        ),
    },
    {
        "id": "category",
        "zh_pattern": r"类目|bsr|类目规模|类目穿透|节点|细分赛道",
        "en_pattern": r"category|bsr|category size|node|sub.?niche",
        "zh": (
            "类目穿透以抽样商品详情页的面包屑构造根→末级类目链，附样本商品在该类目的 BSR 观察值；"
            "类目规模以关键词搜索结果总数作代理估计，并非类目精确 SKU 数。"
            "BSR 基准与规模均为参考值，需结合目标站点实际类目排名与市场工具复核。"
        ),
        "en": (
            "Category analysis builds a root-to-leaf chain from sampled product breadcrumbs, with the "
            "observed BSR of the sample product; category size is proxied by total search results, not "
            "an exact SKU count. Both BSR baseline and size are references to verify against live category "
            "rankings and marketplace tools."
        ),
    },
    {
        "id": "competitor",
        "zh_pattern": r"竞品|竞争对手|listing|页面完整度|预估销量|月销",
        "en_pattern": r"competitor|listing quality|estimated sales|monthly sales",
        "zh": (
            "竞品分析结合搜索卡片与抽样商品详情：价格、评分、评论数、品牌、卖家、BSR；"
            "预估月销按 BSR 幂律启发式估算（15000/√BSR），非真实销量；"
            "页面完整度满分 100，按标题长度、五点数量、图片数、视频、A+ 与价格评分，仅统计已抽样详情行，"
            "未抽样行不评分，避免与详情页口径混用。"
        ),
        "en": (
            "Competitor analysis combines search cards with sampled product details: price, rating, "
            "review count, brand, seller and BSR. Estimated monthly sales is a BSR heuristic (15000/√BSR), "
            "not real sales. Listing quality (max 100) scores title length, bullet count, images, video, "
            "A+ and price, and only covers sampled detail rows to avoid mixing criteria."
        ),
    },
    {
        "id": "sites",
        "zh_pattern": r"站点|美国站|英国站|德国站|日本站|加拿大站|多站点|marketplace|各国|哪些国家",
        "en_pattern": r"marketplace|which (site|country)|us uk de jp ca|multi.?site",
        "zh": (
            "支持 US、UK、DE、JP、CA 五个站点，未指定时使用默认站点（默认 US，可由 DEFAULT_SITE 配置）。"
            "Amazon 搜索/详情、Autocomplete 与 Google Trends 均按站点切换域名/地区；1688 报价为 CNY，"
            "利润测算按汇率换算（默认 7.1）。"
        ),
        "en": (
            "Supported marketplaces: US, UK, DE, JP and CA; default is US (configurable via DEFAULT_SITE). "
            "Amazon search/detail, Autocomplete and Google Trends switch domain/region per marketplace. "
            "1688 quotes are in CNY and converted for profit checks at the configured FX rate (7.1 default)."
        ),
    },
    {
        "id": "data_source",
        "zh_pattern": r"数据来源|数据从哪|准不准|准确|可信|实时|数据靠谱|样本|数据量",
        "en_pattern": r"data source|how accurate|reliable|real.?time|sample size",
        "zh": (
            "数据来源：市场/竞品来自 Amazon 搜索结果页与抽样商品详情页；趋势来自 Google Trends；"
            "关键词来自 Amazon Autocomplete；供应商来自 1688 频道页；利润来自内置规则表。"
            "搜索量、CPC、预估月销、类目规模均为估算并已标注；原始逐条评论需登录未抓取。"
            "所有数据只读采集、不绕过反爬，失败时显式降级并写明原因。"
        ),
        "en": (
            "Sources: market/competitors from Amazon search result pages and sampled product detail pages; "
            "trend from Google Trends; keywords from Amazon Autocomplete; suppliers from 1688 channel "
            "pages; profit from the built-in rule table. Search volume, CPC, estimated monthly sales and "
            "category size are estimates and labeled; raw individual reviews are not scraped. Collection "
            "is read-only without anti-bot bypass, and failures degrade explicitly with reasons."
        ),
    },
    {
        "id": "capability",
        "zh_pattern": r"你能做什么|能做什么|功能|怎么用|如何使用|帮助|支持什么|有什么工具|你是谁|能帮我",
        "en_pattern": r"what can you do|capabilities|how to use|help|which tools|what do you support",
        "zh": (
            "我可以按 11 种意图路由选品请求：完整九步调研、9 个单工具（市场概览/趋势/类目/竞品/评论/关键词/利润/供应商/评分）"
            "以及通用问答。示例：「完整调研 pet water fountain 美国站」「趋势分析 pet water fountain 英国站 过去3个月」"
            "「利润测算 售价 29.99 成本 8.50」「评论分析 wireless earbuds」「亚马逊选品需要注意什么？」。"
            "CLI 命令：/help /tools /clear /cache /exit。"
        ),
        "en": (
            "I route selection requests across 11 intents: full nine-step research, 9 single tools "
            "(market, trend, category, competitor, review, keyword, profit, supplier, score) and general "
            "Q&A. Examples: \"full research pet water fountain US\", \"trend pet water fountain UK past 3 months\", "
            "\"profit 售价 29.99 成本 8.50\", \"review wireless earbuds\", \"what should I check when selecting products?\" "
            "CLI commands: /help /tools /clear /cache /exit."
        ),
    },
)

_ZH_RE = re.compile(r"[\u4e00-\u9fff]")
_GENERIC_ZH = (
    "当前未配置 LLM 或调用不可用，且问题未命中内置选品知识库。你可以换一种更具体的问法，"
    "或直接使用工具请求，例如：「完整调研 pet water fountain 美国站」「趋势分析 pet water fountain」"
    "「关键词研究 宠物饮水机」「利润测算 售价 29.99 成本 8.50」。"
    "内置知识库覆盖：选品流程、注意事项、利润/FBA 费用、趋势、关键词、评论、供应商、评分、类目、竞品、站点与数据来源。"
)
_GENERIC_EN = (
    "No LLM is configured or available, and the question did not match the built-in selection knowledge "
    "base. Try a more specific question or use a tool request, e.g. \"full research pet water fountain US\", "
    "\"trend pet water fountain\", \"keyword pet water fountain\", or \"profit 售价 29.99 成本 8.50\". "
    "The knowledge base covers workflow, precautions, profit/FBA fees, trend, keywords, reviews, suppliers, "
    "scoring, category, competitors, marketplaces and data sources."
)


def _knowledge_answer(
    text: str,
    *,
    zh: bool,
    failure_context: str | None,
    llm_note: str | None,
) -> tuple[str, str]:
    """内置知识库确定性回答；返回 (answer, source)。"""
    matched: list[dict[str, str]] = []
    for entry in _QA_ENTRIES:
        pattern = entry["zh_pattern"] if zh else entry["en_pattern"]
        if re.search(pattern, text, re.IGNORECASE):
            matched.append(entry)
            if len(matched) >= 2:
                break
    body = "\n\n".join(e["zh" if zh else "en"] for e in matched)
    source = "knowledge_base" if matched else "unavailable"
    prefixes: list[str] = []
    if failure_context:
        prefixes.append(
            f"数据获取失败说明：{failure_context}。以下内容为通用建议，不能替代实时数据。"
            if zh else
            f"Data retrieval issue: {failure_context}. The following is general guidance, not live data."
        )
    if llm_note:
        prefixes.append(
            f"（LLM 调用失败已回退内置知识库：{llm_note}）"
            if zh else
            f"(LLM call failed; fell back to the built-in knowledge base: {llm_note})"
        )
    if not matched:
        body = _GENERIC_ZH if zh else _GENERIC_EN
    return "\n\n".join([*prefixes, body]), source


class ProductResearchRouter:
    def __init__(
        self,
        agent: ProductResearchAgent,
        *,
        llm: Any | None = None,
        default_marketplace: str = "US",
        default_target_margin_pct: str = "25",
        fx_cny_per_usd: str = "7.1",
    ) -> None:
        self.agent = agent
        self.llm = llm
        self.default_marketplace = default_marketplace
        self.default_target_margin_pct = str(default_target_margin_pct)
        self.fx_cny_per_usd = str(fx_cny_per_usd)

    # -------------------------------------------------------------- 请求构造
    def build_request(self, intent: IntentResult) -> ResearchRequest:
        extra = intent.additional_params or {}
        return ResearchRequest(
            keyword=intent.keyword,
            marketplace=intent.marketplace,
            timeframe=str(extra.get("timeframe") or "12m"),
            price_usd=str(extra.get("price_usd") or "29.99"),
            unit_cost_usd=str(extra.get("unit_cost_usd") or "8.50"),
            target_margin_pct=str(extra.get("target_margin_pct") or self.default_target_margin_pct),
            limit=int(extra.get("limit") or 20),
            fx_cny_per_usd=self.fx_cny_per_usd,
        )

    # -------------------------------------------------------------- 路由
    def handle(self, text: str) -> RoutedResponse:
        raw = (text or "").strip()
        if not raw:
            raise ValueError("输入不能为空")
        intent = classify_intent(
            raw, default_marketplace=self.default_marketplace, llm=self.llm
        )
        base: dict[str, Any] = {
            "raw_input": raw,
            "intent": intent.intent,
            "intent_label": intent.label,
            "keyword": intent.keyword,
            "marketplace": intent.marketplace,
            "additional_params": dict(intent.additional_params),
            "intent_method": intent.method,
            "intent_reason": intent.reason,
        }

        if intent.intent == "full_pipeline":
            try:
                run = self.agent.run(self.build_request(intent))
            except Exception as exc:  # noqa: BLE001 - 失败显式降级，不中断会话
                failure = f"完整调研执行失败：{type(exc).__name__}: {exc}"
                answer, source = self._answer_question(raw, failure_context=failure)
                return RoutedResponse(
                    **base, route="qna", status="degraded", answer=answer,
                    answer_source=source, fallback_from="full_pipeline",
                    message=f"完整调研执行失败，已降级为通用问答：{type(exc).__name__}: {exc}",
                )
            msg = (
                "完整九步调研完成"
                if run.status == "COMPLETED"
                else f"完整九步调研提前终止：{run.aborted_reason}"
            )
            return RoutedResponse(**base, route="full_pipeline", status="ok", run=run, message=msg)

        if intent.intent in TOOL_INTENTS:
            failed_stage: StageResult | None = None
            failure: str | None = None
            try:
                request = self.build_request(intent)
                stage = self.agent.run_tool(intent.intent, request)
            except Exception as exc:  # noqa: BLE001
                stage = None
                failure = f"单工具执行异常：{type(exc).__name__}: {exc}"
            if stage is not None and stage.status == "ok":
                return RoutedResponse(
                    **base, route="tool", status="ok", stage=stage,
                    message=f"单工具「{intent.label}」执行完成"
                            + ("（缓存命中）" if stage.cached else ""),
                )
            failed_stage = stage
            if failure is None:
                if stage is None:
                    failure = f"无对应工具：{intent.intent}"
                else:
                    failure = (
                        f"单工具「{intent.label}」未取得可用数据：{stage.missing_reason or stage.status}"
                    )
            answer, source = self._answer_question(raw, failure_context=failure)
            return RoutedResponse(
                **base, route="qna", status="degraded", failed_stage=failed_stage,
                answer=answer, answer_source=source, fallback_from=intent.intent,
                message=f"单工具「{intent.label}」失败或无对应工具，已按 FR-002 降级为通用问答：{failure}",
            )

        answer, source = self._answer_question(raw)
        return RoutedResponse(
            **base, route="qna", status="ok", answer=answer, answer_source=source,
            message="通用问答",
        )

    # -------------------------------------------------------------- 通用问答（FR-014）
    def _llm_available(self) -> bool:
        if self.llm is None:
            return False
        available = getattr(self.llm, "is_available", None)
        return bool(callable(available) and available())

    def _answer_question(
        self, text: str, *, failure_context: str | None = None
    ) -> tuple[str, str]:
        zh = bool(_ZH_RE.search(text))
        llm_note: str | None = None
        if self._llm_available():
            system = (
                "你是跨境电商选品助手，只回答选品调研、市场、趋势、竞品、评论、关键词、利润、供应商与评分口径相关问题。"
                "回答语言跟随用户输入；不要编造实时数据、平台实时费率或收益承诺；不确定就明确说明。"
                "涉及具体商品数据时提示用户使用调研或单工具查询。"
                if zh else
                "You are a cross-border e-commerce product selection assistant. Answer only questions about "
                "selection research, market, trend, competitors, reviews, keywords, profit, suppliers and "
                "scoring. Reply in the user's language; never invent live data, live fee rates or return "
                "guarantees; say when unsure; suggest running research tools for product-specific data."
            )
            lines = []
            if failure_context:
                lines.append(
                    ("数据获取失败说明：" if zh else "Data retrieval issue: ") + failure_context
                )
            lines.append(("用户问题：" if zh else "User question: ") + text)
            try:
                reply = self.llm.complete("\n".join(lines), system=system)
                answer = str(reply or "").strip()
                if answer:
                    return answer, "llm"
                llm_note = "空响应"
            except Exception as exc:  # noqa: BLE001 - LLM 失败回退内置知识库
                llm_note = f"{type(exc).__name__}: {exc}"
        answer, source = _knowledge_answer(
            text, zh=zh, failure_context=failure_context, llm_note=llm_note
        )
        return answer, source


def format_response_markdown(resp: RoutedResponse) -> str:
    """CLI / 文本输出：将路由结果格式化为 Markdown（FR-017）。"""
    keyword_display = resp.keyword if (resp.keyword and resp.keyword != resp.raw_input) else "—"
    lines: list[str] = [
        f"> 意图：{resp.intent_label}（`{resp.intent}`，{resp.intent_method}）｜"
        f"关键词：{keyword_display}｜站点：{resp.marketplace}｜路由：{resp.route_label}"
    ]
    if resp.additional_params:
        lines.append(f"> 附加参数：{json.dumps(resp.additional_params, ensure_ascii=False)}")
    if resp.message:
        lines.append(f"> {resp.message}")
    lines.append("")

    if resp.route == "full_pipeline" and resp.run is not None:
        run = resp.run
        lines.append(f"## 完整调研：{run.keyword}（{run.marketplace}）")
        lines.append(
            f"- 状态：{run.status}"
            + (f"｜提前终止原因：{run.aborted_reason}" if run.aborted_reason else "")
            + (f"｜缓存命中：{', '.join(run.cache_hits)}" if run.cache_hits else "｜缓存命中：无")
        )
        lines.append("")
        lines.append(run.report_markdown)
        return "\n".join(lines)

    if resp.route == "tool" and resp.stage is not None:
        stage = resp.stage
        label = STAGE_LABELS.get(stage.stage, stage.stage)
        title_kw = f"{resp.keyword}（{resp.marketplace}）" if keyword_display != "—" else f"（{resp.marketplace}）"
        lines.append(f"## {label}：{title_kw}")
        lines.append(
            f"- 状态：{'完成' if stage.status == 'ok' else stage.status}｜置信度：{stage.confidence}｜"
            f"来源：{stage.source}｜缓存命中：{'是' if stage.cached else '否'}"
        )
        lines.append(f"- 证据：{stage.evidence.evidence}")
        lines.append(f"- 数据更新时间：{stage.evidence.updated_at}")
        lines.append("")
        lines.append("### 关键结果")
        for key, value in stage.data.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                lines.append(f"- {key}: {value}")
            elif (
                isinstance(value, list)
                and len(value) <= 5
                and all(isinstance(x, (str, int, float)) for x in value)
            ):
                lines.append(f"- {key}: {', '.join(str(x) for x in value)}")
        lines.append("")
        lines.append("### 结构化结果（JSON）")
        lines.append("```json")
        lines.append(json.dumps(stage.data, ensure_ascii=False, indent=2, default=str))
        lines.append("```")
        return "\n".join(lines)

    # qna
    lines.append("## 通用问答")
    if resp.fallback_from:
        lines.append(
            f"> 单工具「{INTENT_LABELS.get(resp.fallback_from, resp.fallback_from)}」失败或无对应工具，"
            "已按 FR-002 降级为通用问答。"
        )
    lines.append(resp.answer or "")
    lines.append("")
    lines.append(f"> 回答来源：{resp.answer_source_label}" + (f"｜判定依据：{resp.intent_reason}" if resp.intent_reason else ""))
    return "\n".join(lines)


__all__ = [
    "ANSWER_SOURCE_LABELS",
    "INTENT_DESCRIPTIONS",
    "INTENT_EXAMPLES",
    "ProductResearchRouter",
    "ROUTE_LABELS",
    "RoutedResponse",
    "format_response_markdown",
]
