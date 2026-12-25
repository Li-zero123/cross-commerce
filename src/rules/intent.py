"""选品意图识别（FR-001）：11 种意图的规则优先分类 + 关键词/站点/附加参数抽取。

- 意图：full_pipeline / market_overview / trend / competitor / profit / keyword /
  review / supplier / category / score / qna；
- 无法识别具体意图时默认 qna；未抽取到关键词时使用用户原始输入；
- 仅当规则未命中（问句）且配置了可用 LLM 时尝试 LLM 分类，解析失败回退规则结果（ACC-022）；
- 不做任何外网访问；规则确定性可复算。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Any

INTENTS: tuple[str, ...] = (
    "full_pipeline", "market_overview", "trend", "competitor", "profit",
    "keyword", "review", "supplier", "category", "score", "qna",
)
TOOL_INTENTS: tuple[str, ...] = (
    "market_overview", "trend", "category", "competitor", "review",
    "keyword", "profit", "supplier", "score",
)
INTENT_LABELS: dict[str, str] = {
    "full_pipeline": "完整调研",
    "market_overview": "市场概览",
    "trend": "趋势分析",
    "category": "类目穿透",
    "competitor": "竞品分析",
    "review": "评论分析",
    "keyword": "关键词研究",
    "profit": "利润测算",
    "supplier": "供应商寻源",
    "score": "综合评分",
    "qna": "通用问答",
}
INTENT_DESCRIPTIONS: dict[str, str] = {
    "full_pipeline": "串行执行九步 Pipeline，输出带来源/证据/置信度/更新时间的报告（趋势下行或利润率不足提前终止）",
    "market_overview": "市场容量、价格带、评分/评论概况、品牌集中度、新品占比（Amazon 搜索样本）",
    "trend": "趋势方向/增长率/峰值月份（Google Trends 相对热度）",
    "category": "类目路径、BSR 基准与类目规模代理（商品详情页面包屑）",
    "competitor": "竞品价格/评分/评论数/BSR/预估月销/Listing 页面完整度评分",
    "review": "平均评分、星级分布、情感代理比例、卖点/痛点/改进建议（Customers say 摘要）",
    "keyword": "关键词扩展、核心/长尾/低竞争分组、竞争度与 CPC 估算（Amazon Autocomplete）",
    "profit": "佣金/FBA 配送费/仓储/头程/关税、净利润与利润率（内置规则表）",
    "supplier": "1688 频道页报价、起订量、候选清单与报价区间",
    "score": "五维加权（30/15/25/20/10）综合评分、等级 A-D 与行动建议",
    "qna": "通用选品问答（LLM 可用时由 LLM 回答，否则使用内置知识库降级，不编造数据）",
}
INTENT_EXAMPLES: dict[str, str] = {
    "full_pipeline": "完整调研 pet water fountain 美国站",
    "market_overview": "市场概览 pet water fountain",
    "trend": "趋势分析 pet water fountain 美国站 过去12个月",
    "category": "类目穿透 pet water fountain",
    "competitor": "竞品分析 pet water fountain",
    "review": "评论分析 pet water fountain",
    "keyword": "关键词研究 pet water fountain",
    "profit": "利润测算 售价 29.99 成本 8.50 目标利润率 25%",
    "supplier": "供应商寻源 pet water fountain",
    "score": "综合评分 pet water fountain",
    "qna": "亚马逊选品需要注意什么？",
}
SUPPORTED_MARKETPLACES: tuple[str, ...] = ("US", "UK", "DE", "JP", "CA")
DEFAULT_MARKETPLACE = "US"


@dataclass(frozen=True)
class IntentResult:
    raw_input: str
    intent: str
    keyword: str
    marketplace: str
    additional_params: dict[str, Any]
    method: str = "rule"  # rule | llm | fallback
    matched: bool = False
    confidence: str = "High"  # High | Medium | Low
    reason: str = ""

    @property
    def label(self) -> str:
        return INTENT_LABELS.get(self.intent, self.intent)


_QUESTION_RE = re.compile(
    r"怎么|如何|为什么|为何|什么是|是什么|能否|是否可以|可否|该不该|值不值得|"
    r"注意事项?|吗[?？]?|呢[?？]?$|[?？]|"
    r"^\s*(?:what|how|why|when|which|who|should|can|is|are|do|does)\b",
    re.IGNORECASE,
)
_HOWTO_RE = re.compile(
    r"怎么做|如何做|如何开展|怎么进行|怎么开始|流程是什么|步骤是什么|要注意什么|"
    r"\bhow\s+to\b",
    re.IGNORECASE,
)

# 显式工具/调研短语（顺序即优先级；先具体工具后通用「调研/选品」）
_EXPLICIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("full_pipeline", re.compile(
        r"完整(?:选品)?调研|选品调研|九步|全流程|\bfull\s*(?:pipeline|research)\b", re.IGNORECASE)),
    ("market_overview", re.compile(
        r"市场概览|市场容量|市场规模|市场(?:分析|怎么样|如何|前景|情况)|\bmarket\s*(?:overview|size|analysis)\b",
        re.IGNORECASE)),
    ("trend", re.compile(r"趋势(?:分析)?|\btrends?\b", re.IGNORECASE)),
    ("category", re.compile(r"类目穿透|类目|\bcategor(?:y|ies)\b", re.IGNORECASE)),
    ("competitor", re.compile(r"竞品(?:分析)?|竞争对手|\bcompetitors?\b|\bcompetition\b", re.IGNORECASE)),
    ("review", re.compile(r"评论(?:分析)?|评价|\breviews?\b|差评", re.IGNORECASE)),
    ("keyword", re.compile(r"关键词(?:研究)?|搜索词|\bkeywords?\b", re.IGNORECASE)),
    ("profit", re.compile(r"利润测算|利润|\bprofit\b|\bmargin\b", re.IGNORECASE)),
    ("supplier", re.compile(r"供应商(?:寻源)?|货源|1688|\bsuppliers?\b|找工厂", re.IGNORECASE)),
    ("score", re.compile(r"综合评分|评分|打分|\bscore\b", re.IGNORECASE)),
)
_GENERIC_RESEARCH_RE = re.compile(r"选品|调研|分析|\bresearch\b|\banaly[sz]e\b", re.IGNORECASE)

_QUOTED_RE = re.compile(r"[「『\"“']([^」』\"”']{2,})[」』\"”']")

_MARKETPLACE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("US", re.compile(r"美国站|美国|amazon\.com|\bUS\b|\bUSA\b", re.IGNORECASE)),
    ("UK", re.compile(r"英国站|英国|amazon\.co\.uk|\bUK\b", re.IGNORECASE)),
    ("DE", re.compile(r"德国站|德国|amazon\.de|\bDE\b", re.IGNORECASE)),
    ("JP", re.compile(r"日本站|日本|日亚|amazon\.co\.jp|\bJP\b", re.IGNORECASE)),
    ("CA", re.compile(r"加拿大站|加拿大|amazon\.ca|\bCA\b", re.IGNORECASE)),
)
# 句首问句引导词：无引号/站点/参数时优先归为通用问答（如 "what is a good profit margin"）
_LEADING_QUESTION_RE = re.compile(
    r"^\s*(?:怎么|如何|为什么|为何|什么是|是什么|请问|能否|是否可以|"
    r"what|how|why|when|which|who|should|can|is|are|do|does)\b|"
    r"^\s*(?:怎么|如何|为什么|为何|什么是|是什么|请问|能否|是否可以)",
    re.IGNORECASE,
)

# 关键词清洗：中文功能/指令/工具词（按长度降序替换）
_ZH_NOISE = sorted(
    {
        "美国站", "英国站", "德国站", "日本站", "加拿大站", "站点", "美国", "英国", "德国", "日本", "加拿大",
        "亚马逊", "完整调研", "选品调研", "市场概览", "市场分析", "市场", "概览", "趋势分析", "趋势",
        "类目穿透", "类目", "竞品分析", "竞品", "竞争对手", "评论分析", "评论", "评价", "关键词研究",
        "关键词", "搜索词", "利润测算", "利润", "供应商寻源", "供应商", "货源", "综合评分", "评分",
        "打分", "九步", "全流程", "请帮我", "帮我", "帮忙", "麻烦", "请", "查一下", "看一下", "看看",
        "分析一下", "分析", "调研一下", "调研", "研究一下", "研究", "做一次", "进行", "关于", "有关",
        "我想要", "想要", "给我", "列出", "查询", "测算", "评估", "判断", "完整", "详细", "全面",
        "选品", "品类", "产品", "商品", "这个", "这款", "一下", "一次", "一个", "怎么样", "怎么",
        "如何", "什么", "是否", "适合", "谢谢", "你好", "了解", "显示", "展示", "计算", "查",
        "怎么做", "需要注意", "注意", "有哪些", "哪些", "可以", "需要", "做",
        "的", "在", "和", "与", "及", "以及", "吗", "呢", "啊", "吧", "了",
    },
    key=len,
    reverse=True,
)
_EN_NOISE_RE = re.compile(
    r"\b(?:a|an|the|for|of|on|in|at|to|and|with|about|me|please|show|check|find|list|give|"
    r"full|pipeline|research|analyze|analyse|analysis|report|data|"
    r"market|overview|size|trend|trends|category|categories|competitor|competitors|competition|"
    r"review|reviews|keyword|keywords|profit|margin|supplier|suppliers|score|rating|ratings|"
    r"amazon|marketplace|site|us|usa|uk|de|jp|ca|what|is|are|how|do|does|good|best|top)\b",
    re.IGNORECASE,
)


def _detect_marketplace(text: str, default_marketplace: str) -> tuple[str, bool]:
    fallback = default_marketplace if default_marketplace in SUPPORTED_MARKETPLACES else DEFAULT_MARKETPLACE
    for code, pattern in _MARKETPLACE_PATTERNS:
        if pattern.search(text):
            return code, True
    return fallback, False


def _extract_additional_params(text: str) -> dict[str, Any]:
    params: dict[str, Any] = {}
    low = text.lower()
    if re.search(r"5\s*(?:年|y\b)|过去\s*5\s*年|五年", low):
        params["timeframe"] = "5y"
    elif re.search(r"过去\s*3\s*个?月|近\s*3\s*个?月|3\s*(?:个月|m\b)", low):
        params["timeframe"] = "3m"
    elif re.search(r"过去\s*6\s*个?月|近\s*6\s*个?月|6\s*(?:个月|m\b)|半年", low):
        params["timeframe"] = "6m"
    elif re.search(r"过去\s*12\s*个?月|近\s*12\s*个?月|12\s*(?:个月|m\b)|一年|1\s*年", low):
        params["timeframe"] = "12m"

    price = re.search(
        r"(?:售价|价格|定价|卖价|卖|price)\s*(?:为|是|=|:|：)?\s*\$?\s*(\d+(?:\.\d+)?)", text, re.IGNORECASE
    )
    if price:
        params["price_usd"] = price.group(1)
    cost = re.search(
        r"(?:成本价|成本|采购价|进价|cost)\s*(?:为|是|=|:|：)?\s*\$?\s*(\d+(?:\.\d+)?)", text, re.IGNORECASE
    )
    if cost:
        params["unit_cost_usd"] = cost.group(1)
    margin = re.search(
        r"(?:目标利润率|目标毛利|利润率|margin)\s*(?:为|是|=|:|：)?\s*(\d+(?:\.\d+)?)\s*%?", text, re.IGNORECASE
    )
    if margin:
        params["target_margin_pct"] = margin.group(1)
    limit = re.search(r"(?:采集|取|前|top)\s*(\d+)\s*(?:条|个|件)?", text, re.IGNORECASE)
    if limit:
        params["limit"] = int(limit.group(1))
    return params


def _extract_keyword(raw: str, text: str, marketplace_explicit: bool) -> str:
    quoted = _QUOTED_RE.search(text)
    if quoted:
        candidate = quoted.group(1).strip()
        if candidate:
            return candidate
    cleaned = text
    # 去掉附加参数片段（价格/成本/利润率/时间范围/条数/站点），避免混入关键词
    cleaned = re.sub(
        r"(?:售价|价格|定价|卖价|卖|price|成本价|成本|采购价|进价|cost|目标利润率|目标毛利|利润率|margin)"
        r"\s*(?:为|是|=|:|：)?\s*\$?\s*\d+(?:\.\d+)?\s*%?",
        " ", cleaned, flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"(?:过去|近)?\s*\d+\s*(?:个月|年|m\b|y\b)|半年|一年", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?:采集|取|前|top)\s*\d+\s*(?:条|个|件)?", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\$?\s*\d+(?:\.\d+)?\s*%", " ", cleaned)
    for code, pattern in _MARKETPLACE_PATTERNS:
        cleaned = pattern.sub(" ", cleaned)
    cleaned = re.sub(r"amazon\.(?:com|co\.uk|de|co\.jp|ca)", " ", cleaned, flags=re.IGNORECASE)
    for word in _ZH_NOISE:
        cleaned = cleaned.replace(word, " ")
    cleaned = _EN_NOISE_RE.sub(" ", cleaned)
    # 去掉标点符号与多余空白（保留字母/数字/汉字/连字符/&）
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\s\-&]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -&")
    if cleaned:
        return cleaned
    return raw.strip()


def classify_by_rules(text: str, *, default_marketplace: str = DEFAULT_MARKETPLACE) -> IntentResult:
    """纯规则意图识别（不访问网络/LLM）。"""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("输入不能为空")
    marketplace, marketplace_explicit = _detect_marketplace(raw, default_marketplace)
    additional = _extract_additional_params(raw)

    # 纯「怎么做/如何做」类问句（无显式商品词/站点/参数）优先归为 qna
    question_like = (
        _HOWTO_RE.search(raw) or _LEADING_QUESTION_RE.search(raw)
    ) and not _QUOTED_RE.search(raw) and not marketplace_explicit and not additional
    if question_like:
        keyword = _extract_keyword(raw, raw, marketplace_explicit)
        return IntentResult(
            raw_input=raw, intent="qna", keyword=keyword, marketplace=marketplace,
            additional_params=additional, method="rule", matched=False, confidence="Medium",
            reason="检测到问句引导词且未指定商品/站点/参数，归为通用问答（qna）",
        )

    for intent, pattern in _EXPLICIT_PATTERNS:
        if pattern.search(raw):
            keyword = _extract_keyword(raw, raw, marketplace_explicit)
            confidence = "High" if keyword != raw else "Medium"
            return IntentResult(
                raw_input=raw, intent=intent, keyword=keyword, marketplace=marketplace,
                additional_params=additional, method="rule", matched=True, confidence=confidence,
                reason=f"规则命中「{INTENT_LABELS[intent]}」关键词",
            )

    if not _QUESTION_RE.search(raw) and _GENERIC_RESEARCH_RE.search(raw):
        keyword = _extract_keyword(raw, raw, marketplace_explicit)
        confidence = "Medium" if keyword != raw else "Low"
        return IntentResult(
            raw_input=raw, intent="full_pipeline", keyword=keyword, marketplace=marketplace,
            additional_params=additional, method="rule", matched=True, confidence=confidence,
            reason="未指定单一工具但包含调研/分析诉求，按完整调研处理",
        )

    keyword = _extract_keyword(raw, raw, marketplace_explicit)
    return IntentResult(
        raw_input=raw, intent="qna", keyword=keyword, marketplace=marketplace,
        additional_params=additional, method="rule", matched=False, confidence="Low",
        reason="未匹配具体工具/调研关键词，默认归为通用问答（qna）",
    )


def _strip_json_fence(text: str) -> str:
    body = str(text or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z]*\s*", "", body)
        body = re.sub(r"\s*```$", "", body)
    start, end = body.find("{"), body.rfind("}")
    if start != -1 and end != -1 and end > start:
        return body[start:end + 1]
    return body


def _classify_with_llm(
    rule: IntentResult, llm: Any, *, default_marketplace: str = DEFAULT_MARKETPLACE
) -> IntentResult:
    provider = type(llm).__name__
    system = (
        "你是跨境电商选品助手的意图分类器。只输出一个 JSON 对象，不要输出解释。"
        f"可选 intent：{', '.join(INTENTS)}；无法判断用 qna。"
        "marketplace 只能是 US/UK/DE/JP/CA。keyword 为提取出的商品/品类关键词（尽量保留原文语言）。"
    )
    prompt = (
        f"用户输入：{rule.raw_input}\n"
        f"规则已抽取关键词：{rule.keyword}\n"
        f"默认站点：{default_marketplace}\n"
        '输出格式：{"intent":"...","keyword":"...","marketplace":"US"}'
    )
    raw_reply = llm.complete(prompt, system=system)
    payload = json.loads(_strip_json_fence(raw_reply))
    if not isinstance(payload, dict):
        raise ValueError("LLM 返回不是 JSON 对象")
    intent = str(payload.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        raise ValueError(f"LLM 返回非法 intent: {intent!r}")
    keyword = str(payload.get("keyword") or "").strip() or rule.keyword
    marketplace = str(payload.get("marketplace") or rule.marketplace).strip().upper()
    if marketplace not in SUPPORTED_MARKETPLACES:
        marketplace = rule.marketplace
    return replace(
        rule,
        intent=intent,
        keyword=keyword,
        marketplace=marketplace,
        method="llm",
        matched=intent != "qna",
        confidence="Medium",
        reason=f"规则未命中，由 LLM（{provider}）分类为「{INTENT_LABELS[intent]}」",
    )


def classify_intent(
    text: str,
    *,
    default_marketplace: str = DEFAULT_MARKETPLACE,
    llm: Any | None = None,
) -> IntentResult:
    """意图识别入口：规则优先；规则未命中且配置了可用 LLM 时尝试 LLM，失败回退规则（ACC-022）。

    仅当规则输出为「低置信默认 qna」时咨询 LLM；显式工具词与已由规则判定的问句（「怎么做」等）不调用 LLM。
    """
    rule = classify_by_rules(text, default_marketplace=default_marketplace)
    if rule.matched or rule.confidence != "Low" or llm is None:
        return rule
    available = getattr(llm, "is_available", None)
    if not callable(available) or not available():
        return rule
    try:
        return _classify_with_llm(rule, llm, default_marketplace=default_marketplace)
    except Exception as exc:  # noqa: BLE001 - LLM 解析失败不得中断，回退规则默认
        return replace(
            rule,
            method="fallback",
            reason=f"LLM 意图解析失败，回退规则默认（{rule.intent}）：{type(exc).__name__}: {exc}",
        )


__all__ = [
    "DEFAULT_MARKETPLACE",
    "INTENTS",
    "INTENT_DESCRIPTIONS",
    "INTENT_EXAMPLES",
    "INTENT_LABELS",
    "IntentResult",
    "SUPPORTED_MARKETPLACES",
    "TOOL_INTENTS",
    "classify_by_rules",
    "classify_intent",
]
