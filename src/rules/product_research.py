"""选品调研九步确定性计算与显式降级结构（FR-003 ~ FR-013；01_选品调研九步流程业务说明.md）。

原则：
- 数据源不可用/失败 → 显式降级：空结构 + Low 置信度 + 缺失原因，流程继续，绝不编造；
- 趋势下行、利润率 < 目标利润率 → 提前终止；
- 综合评分五维加权（30/15/25/20/10），缺失维度排除分母并标注覆盖度，不按 0 分计；
- 金额统一 Decimal；零分母返回 None。
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Sequence

from src.domain.money import quantize_cent, to_decimal

STAGES = (
    "market_overview", "trend", "category", "competitor", "review",
    "keyword", "profit", "supplier", "score",
)
STAGE_LABELS = {
    "market_overview": "市场概览", "trend": "趋势分析", "category": "类目穿透",
    "competitor": "竞品分析", "review": "评论分析", "keyword": "关键词研究",
    "profit": "利润测算", "supplier": "供应商寻源", "score": "综合评分",
}
WEIGHTS = {
    "demand": Decimal("0.30"),
    "trend": Decimal("0.15"),
    "competition": Decimal("0.25"),
    "profit": Decimal("0.20"),
    "supply": Decimal("0.10"),
}
DIMENSION_LABELS = {
    "demand": "市场需求", "trend": "趋势", "competition": "竞争",
    "profit": "盈利能力", "supply": "供应链",
}
DEFAULT_PROFIT_ASSUMPTIONS: dict[str, Any] = {
    "price_usd": "29.99",
    "unit_cost_usd": "8.50",
    "size_tier": "small_standard",
    "freight_usd": "2.00",
    "tariff_rate_pct": "5.00",
    "commission_rate_pct": "15.00",
    "commission_min_usd": "0.30",
    "storage_usd": "0.25",
}
# FBA 配送费按尺寸档位查表（内置可配置规则表，非实时平台费率）
FBA_FEE_BY_TIER = {
    "small_standard": "3.22",
    "large_standard": "4.88",
    "oversize": "9.50",
}
# 关键词竞争度：按词数启发式（FR-009：>=5 低竞争，>=3 中等，其余高竞争）
KEYWORD_COMPETITION_CPC_USD = {"low": "0.50", "medium": "0.80", "high": "1.20"}
# 评论摘要（Amazon「Customers say」）关键词词典：用于提取高频卖点/痛点并映射改进建议
REVIEW_PROS_LEXICON: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("运行安静", ("super quiet", "quiet", "silent", "low noise")),
    ("易于清洁", ("easy to clean", "easy clean", "cleaning is easy")),
    ("易于组装", ("easy to assemble", "easy to put together", "easy to set up", "easy assembly")),
    ("做工质量好", ("great quality", "good quality", "high quality", "durable", "sturdy")),
    ("性价比高", ("worth the money", "worth it", "great value", "good value")),
    ("容量合适", ("capacity", "large tank", "water capacity", "holds a lot")),
    ("宠物喜欢", ("cats love", "cat loves", "dogs love", "pets love", "drink more")),
    ("过滤效果好", ("filtration", "fresh water")),
    # 通用消费品 / 3C 词典（非宠物类目也可命中）
    ("性能流畅", ("fast performance", "responsive", "smooth performance", "no lag")),
    ("电池续航好", ("long battery", "battery lasts", "all day battery", "great battery life", "good battery life")),
    ("充电速度快", ("fast charging", "charges fast", "quick charge")),
    ("拍照效果好", ("great camera", "good camera", "camera quality is", "sharp photos")),
    ("屏幕显示好", ("great screen", "bright screen", "good display", "vivid colors")),
    ("音质好", ("good sound", "great sound", "sound quality is")),
    ("外观好看", ("looks good", "looks great", "sleek design", "premium feel")),
    ("易于使用", ("easy to use", "user friendly", "intuitive")),
)
REVIEW_PAINS_LEXICON: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("水泵/电机故障", ("stopped working", "pump stopped", "pump fail", "pump died", "stopped pumping", "died", "broke", "broken"),
     "更换高可靠水泵并增加寿命测试与质保，详情页标注质保期"),
    ("噪音偏大", ("noisy", "loud", "noise"), "优化水泵减震与结构降噪，并标注实测分贝"),
    ("漏水/渗水", ("leak", "leaking", "leaked", "spills"), "改进密封圈与水箱结构，出厂做漏水测试"),
    ("清洁/安装困难", ("hard to clean", "difficult to clean", "hard to assemble", "hard to set up"),
     "改进可拆结构与防垢设计，附图文清洁/安装说明"),
    ("滤芯/耗材成本", ("filter cost", "filters expensive", "replacement filters"), "优化滤芯成本与更换周期，提供耗材套餐"),
    ("容量不足", ("too small", "small tank", "not enough water"), "提供更大容量版本或标注适用宠物数量"),
    # 通用消费品 / 3C 词典（非宠物类目也可命中）
    ("电池/续航问题", ("battery drains", "poor battery", "battery dies", "drains battery", "short battery life"),
     "提升电池容量与功耗优化，详情页标注实测续航"),
    ("充电问题", ("won't charge", "does not charge", "charging issue", "charging stopped", "slow charging"),
     "改进充电接口与电路保护，随附合规充电配件"),
    ("过热", ("overheating", "gets hot", "too hot"), "优化散热结构与温控保护，补充高温测试"),
    ("卡顿/性能慢", ("slow performance", "laggy", "freezes", "keeps crashing", "crashes often"),
     "优化系统/固件性能并延长老化测试"),
    ("屏幕/显示问题", ("screen cracked", "screen issue", "dead pixels", "dim screen", "display issue"),
     "加强屏幕/面板质检与包装防护"),
    ("拍照/音质差", ("bad camera", "poor camera", "bad sound", "poor sound", "poor audio"),
     "提升影像/音频模组规格并在详情页说明"),
    ("连接/兼容问题", ("won't connect", "connectivity issue", "bluetooth issue", "not compatible"),
     "完善配对/兼容性测试并给出兼容清单"),
    ("做工/耐用性问题", ("cheap feel", "flimsy", "broke easily", "poor build quality"),
     "提高结构与用料标准，增加可靠性测试"),
    ("描述不符/缺件", ("not as described", "missing parts", "missing pieces", "different from picture"),
     "核对详情描述与实物一致，完善出库配件清单"),
    ("客服/物流问题", ("poor service", "late delivery", "shipping was slow", "bad service"),
     "改进发货时效与售后响应流程"),
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pct(value: Decimal) -> Decimal:
    return quantize_cent(value)


@dataclass(frozen=True)
class Evidence:
    source: str
    evidence: str
    confidence: str  # High | Medium | Low
    updated_at: str = field(default_factory=_now)

    def as_dict(self) -> dict[str, str]:
        return {
            "来源": self.source, "证据": self.evidence,
            "置信度": self.confidence, "数据更新时间": self.updated_at,
        }


@dataclass(frozen=True)
class StageResult:
    stage: str
    status: str  # ok | degraded | aborted | skipped
    confidence: str
    source: str
    missing_reason: str | None
    data: dict[str, Any]
    evidence: Evidence
    cached: bool = False

    @property
    def degraded(self) -> bool:
        return self.status == "degraded"


def degraded_stage(
    stage: str,
    missing_reason: str,
    *,
    empty_data: dict[str, Any] | None = None,
    source: str = "未接入",
    extra: dict[str, Any] | None = None,
) -> StageResult:
    data = {
        "status": "degraded",
        "confidence": "Low",
        "missing_reason": missing_reason,
        **(empty_data or {}),
        **(extra or {}),
    }
    return StageResult(
        stage=stage, status="degraded", confidence="Low", source=source,
        missing_reason=missing_reason, data=data,
        evidence=Evidence(source, missing_reason, "Low"),
    )


def parse_price(text: Any) -> Decimal | None:
    if text is None:
        return None
    import re

    raw = re.sub(r"(?<=\d)\.{2,}(?=\d)", ".", str(text))
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", raw)
    if not m:
        return None
    try:
        return to_decimal(m.group(1).replace(",", ""))
    except ValueError:
        return None


def parse_rating(text: Any) -> Decimal | None:
    if text is None:
        return None
    import re

    m = re.search(r"(\d(?:\.\d)?)\s*(?:out of 5|/5|星)", str(text), flags=re.IGNORECASE)
    if not m:
        m = re.search(r"^(\d(?:\.\d)?)$", str(text).strip())
    if not m:
        return None
    try:
        return to_decimal(m.group(1))
    except ValueError:
        return None


def parse_review_count(text: Any) -> int | None:
    """解析评论数：支持 (8)、(1.5K)、(2.3M)、1,234 ratings 等 Amazon 卡片格式。"""
    if text is None:
        return None
    import re

    s = str(text).replace(",", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KkMm千万]?)", s)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit in ("K", "k", "千"):
        num *= 1000
    elif unit in ("M", "m"):
        num *= 1_000_000
    elif unit == "万":
        num *= 10000
    return int(round(num))


def _brand_of(item: Mapping[str, Any]) -> str | None:
    """仅使用显式品牌字段；搜索卡片无品牌字段时返回 None，不按标题首词臆造品牌。"""
    for key in ("品牌", "brand", "Brand"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _stats(values: Sequence[Decimal]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "median": None, "min": None, "max": None, "std": None}
    nums = [float(v) for v in values]
    return {
        "count": len(nums),
        "mean": str(quantize_cent(Decimal(str(statistics.mean(nums))))),
        "median": str(quantize_cent(Decimal(str(statistics.median(nums))))),
        "min": str(min(values)),
        "max": str(max(values)),
        "std": str(quantize_cent(Decimal(str(statistics.pstdev(nums))))) if len(nums) > 1 else "0.00",
    }


def _detail_brand(product: Mapping[str, Any], details: Mapping[str, Mapping[str, Any]] | None) -> str | None:
    brand = _brand_of(product)
    if brand:
        return brand
    asin = str(product.get("ASIN") or "")
    detail = (details or {}).get(asin)
    if detail and detail.get("brand"):
        return str(detail["brand"]).strip()
    return None


def analyze_market(
    products: Sequence[Mapping[str, Any]],
    *,
    details: Mapping[str, Mapping[str, Any]] | None = None,
    total_results: int | None = None,
) -> StageResult:
    """市场概览：价格/评分/评论统计、品牌集中度、新品占比（启发式）。

    商品总数取 Amazon 搜索页展示的结果总数（约数）；品牌优先取抽样商品详情页品牌字段。
    """
    if not products:
        return degraded_stage(
            "market_overview", "Amazon 搜索结果为空（可能 403/验证码/无网络），无法统计市场样本",
            empty_data={"sample_size": 0, "total_results": total_results, "price_stats": _stats([]),
                        "rating_stats": _stats([]), "review_stats": _stats([]), "brand_count": 0,
                        "brand_concentration": None, "top_brands": [], "new_product_ratio": None},
            source="Amazon 搜索结果页",
        )
    prices = [p for p in (parse_price(x.get("价格")) for x in products) if p is not None]
    ratings = [r for r in (parse_rating(x.get("评分")) for x in products) if r is not None]
    reviews = [Decimal(v) for v in (parse_review_count(x.get("评论数")) for x in products) if v is not None]
    brands: dict[str, int] = {}
    new_count = 0
    brand_rows = 0
    detail_brand_rows = 0
    for item in products:
        title = str(item.get("商品标题") or "")
        brand = _detail_brand(item, details)
        if brand is not None:
            brands[brand] = brands.get(brand, 0) + 1
            brand_rows += 1
            if not _brand_of(item):
                detail_brand_rows += 1
        if any(k in title.lower() for k in ("new", "2026", "升级", "upgraded")):
            new_count += 1
    top_brands = sorted(brands.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    concentration = (
        _pct(Decimal(sum(c for _, c in top_brands[:3])) / Decimal(brand_rows) * Decimal(100))
        if brand_rows else None
    )
    data = {
        "sample_size": len(products),
        "total_results": total_results,
        "total_results_basis": (
            "Amazon 搜索结果页展示的结果总数（约数，不等于完整市场容量）"
            if total_results is not None else None
        ),
        "price_stats": _stats(prices),
        "rating_stats": _stats(ratings),
        "review_stats": _stats(reviews),
        "brand_count": len(brands) if brand_rows else None,
        "brand_concentration": str(concentration) if concentration is not None else None,  # Top3 占比 %
        "top_brands": [{"brand": b, "count": c} for b, c in top_brands],
        "brand_sample_size": brand_rows,
        "brand_note": (
            (f"品牌字段来自搜索卡片与抽样商品详情页（{brand_rows} 个已知品牌，其中详情页补充 {detail_brand_rows} 个）；"
             "集中度为样本内占比，非全量市场份额")
            if brand_rows else
            "搜索卡片与抽样详情页均无品牌字段，品牌数量与集中度标未知，不按标题首词臆造"
        ),
        "new_product_count": new_count,
        "new_product_ratio": str(_pct(Decimal(new_count) / Decimal(len(products)) * Decimal(100))),
        "new_product_basis": "标题含 new/2026/升级 的启发式占比，非平台新品认证",
    }
    return StageResult(
        "market_overview", "ok", "Medium", "Amazon 搜索结果页", None, data,
        Evidence("Amazon 搜索结果页",
                 f"搜索样本 {len(products)} 条；仅代表前 N 个结果，不等于完整市场容量"
                 + (f"；结果总数约 {total_results}" if total_results is not None else ""), "Medium"),
    )


def _listing_quality_from_detail(detail: Mapping[str, Any], price_present: bool) -> tuple[int, dict[str, int]]:
    title = str(detail.get("title") or "")
    bullets = detail.get("bullets") or []
    images = int(detail.get("image_count") or 0)
    parts = {
        "title": 25 if len(title) >= 80 else (15 if len(title) >= 40 else 5),
        "bullets": 25 if len(bullets) >= 5 else (15 if len(bullets) >= 3 else (5 if bullets else 0)),
        "images": 20 if images >= 7 else (10 if images >= 4 else (5 if images >= 1 else 0)),
        "video": 10 if detail.get("has_video") else 0,
        "aplus": 10 if detail.get("has_aplus") else 0,
        "price": 10 if price_present else 0,
    }
    return sum(parts.values()), parts


def _estimated_monthly_sales(bsr: Sequence[Mapping[str, Any]] | None) -> int | None:
    """按 BSR 启发式估算月销量：15000 / sqrt(BSR)，取观测到的最高排名（通常为根类目）；非真实销量。"""
    if not bsr:
        return None
    ranks = [int(x.get("rank")) for x in bsr if x.get("rank")]
    if not ranks:
        return None
    rank = max(ranks)
    if rank <= 0:
        return None
    return max(30, int(round(15000 / (rank ** 0.5))))


def analyze_competitors(
    products: Sequence[Mapping[str, Any]],
    *,
    details: Mapping[str, Mapping[str, Any]] | None = None,
) -> StageResult:
    """竞品分析：搜索卡片 + 抽样商品详情（BSR/预估销量/品牌/Listing 质量评分）。"""
    if not products:
        return degraded_stage(
            "competitor", "无竞品样本（Amazon 搜索结果为空）",
            empty_data={"competitor_count": 0, "asins": [], "price_range": None,
                        "avg_rating": None, "listing_quality": None},
            source="Amazon 搜索结果页",
        )
    prices = [p for p in (parse_price(x.get("价格")) for x in products) if p is not None]
    ratings = [r for r in (parse_rating(x.get("评分")) for x in products) if r is not None]
    rows = []
    detail_rows = 0
    for item in products:
        title = str(item.get("商品标题") or "")
        asin = str(item.get("ASIN") or "")
        detail = (details or {}).get(asin)
        price_dec = parse_price(item.get("价格"))
        rating_dec = parse_rating(item.get("评分"))
        row: dict[str, Any] = {
            "asin": asin,
            "title": title,
            "price": str(price_dec) if price_dec is not None else None,
            "rating": str(rating_dec) if rating_dec is not None else None,
            "review_count": parse_review_count(item.get("评论数")),
            "brand": _brand_of(item),
            "detail_status": "search_card_only",
            "quality_basis": "仅搜索卡片可见字段（标题/图片/链接/价格）",
        }
        if detail:
            detail_rows += 1
            quality, parts = _listing_quality_from_detail(detail, price_dec is not None)
            bsr = list(detail.get("bsr") or [])
            row.update({
                "title": detail.get("title") or title,
                "price": detail.get("price") or row["price"],
                "brand": detail.get("brand") or row["brand"],
                "seller": detail.get("seller"),
                "rating": detail.get("rating") or row["rating"],
                "review_count": detail.get("review_count") if detail.get("review_count") is not None else row["review_count"],
                "bsr": bsr,
                "bsr_primary": bsr[0] if bsr else None,
                "estimated_monthly_sales": _estimated_monthly_sales(bsr),
                "estimated_sales_basis": "按 BSR 启发式估算（15000/√BSR），非真实销量",
                "bullet_count": len(detail.get("bullets") or []),
                "image_count": int(detail.get("image_count") or 0),
                "has_video": bool(detail.get("has_video")),
                "has_aplus": bool(detail.get("has_aplus")),
                "listing_quality_score": quality,
                "quality_parts": parts,
                "quality_basis": "商品详情页：标题/五点/图片/视频/A+/价格（满分 100）",
                "detail_status": "ok",
            })
        else:
            row.update({
                "listing_quality_score": None,
                "quality_note": "未抽样到详情页，页面完整度不评分（避免与详情页 100 分口径混用）",
            })
        rows.append(row)

    rated_rows = [r for r in rows if r["detail_status"] == "ok" and r.get("listing_quality_score") is not None]
    quality_avg = (
        quantize_cent(Decimal(sum(r["listing_quality_score"] for r in rated_rows)) / Decimal(len(rated_rows)))
        if rated_rows else None
    )
    data = {
        "competitor_count": len(rows),
        "asins": [r["asin"] for r in rows if r["asin"]],
        "price_range": [str(min(prices)), str(max(prices))] if prices else None,
        "avg_rating": str(quantize_cent(sum(ratings) / Decimal(len(ratings)))) if ratings else None,
        "listing_quality_avg": str(quality_avg) if quality_avg is not None else None,
        "listing_quality_sample": len(rated_rows),
        "listing_quality_basis": "仅统计抽样详情页行（标题/五点/图片/视频/A+/价格，满分 100）；未抽样行不评分",
        "detail_coverage": f"{detail_rows}/{len(rows)}",
        "competitors": rows,
    }
    confidence = "Medium" if detail_rows else "Low"
    return StageResult(
        "competitor", "ok", confidence, "Amazon 搜索结果页 + 商品详情页", None, data,
        Evidence("Amazon 搜索结果页 + 商品详情页",
                 f"聚合 {len(rows)} 个 ASIN；抽样详情 {detail_rows} 个（BSR/预估销量/页面完整度）；"
                 "未抽样行不计算页面完整度", confidence),
    )


def _extract_review_aspects(summaries: Sequence[tuple[str, str]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """从 Amazon「Customers say」摘要按词典提取好评点/痛点，并由痛点映射改进建议。"""
    pros: list[dict[str, Any]] = []
    for label, keywords in REVIEW_PROS_LEXICON:
        hits: list[str] = []
        asins: list[str] = []
        for asin, text in summaries:
            lower = text.lower()
            matched = [k for k in keywords if k in lower]
            if matched:
                hits.append(matched[0])
                asins.append(asin)
        if asins:
            pros.append({"label": label, "keywords": sorted(set(hits)), "mentions": len(asins), "asins": asins})
    pains: list[dict[str, Any]] = []
    for label, keywords, suggestion in REVIEW_PAINS_LEXICON:
        hits = []
        asins = []
        for asin, text in summaries:
            lower = text.lower()
            matched = [k for k in keywords if k in lower]
            if matched:
                hits.append(matched[0])
                asins.append(asin)
        if asins:
            pains.append({
                "label": label, "keywords": sorted(set(hits)), "mentions": len(asins), "asins": asins,
                "improvement": suggestion,
            })
    pros.sort(key=lambda x: (-x["mentions"], x["label"]))
    pains.sort(key=lambda x: (-x["mentions"], x["label"]))
    improvements = [f"针对「{p['label']}」：{p['improvement']}（摘要提及 {p['mentions']} 个商品）" for p in pains]
    return pros, pains, improvements


def analyze_reviews(
    products: Sequence[Mapping[str, Any]],
    *,
    context_asins: Sequence[str] | None = None,
    details: Mapping[str, Mapping[str, Any]] | None = None,
) -> StageResult:
    """评论分析：抽样商品详情页的星级分布 + Customers say 摘要；无摘要时文本洞察显式降级。"""
    empty_text = {
        "sentiment": None, "pros": [], "pains": [], "improvements": [],
        "text_analysis_status": "degraded",
        "text_analysis_missing_reason": "无评论文本数据源：情感比例、高频卖点、痛点与改进建议未生成",
    }
    details_map = {k: v for k, v in (details or {}).items() if v}
    if details_map:
        card_by_asin = {str(p.get("ASIN") or ""): p for p in products}
        ratings: list[tuple[Decimal, Decimal]] = []
        counts: list[int] = []
        hist_rows: list[tuple[dict[int, Decimal], Decimal]] = []
        summaries: list[tuple[str, str]] = []
        for asin, detail in details_map.items():
            card = card_by_asin.get(asin, {})
            rating = parse_rating(detail.get("rating")) or parse_rating(card.get("评分"))
            count = detail.get("review_count")
            if count is None:
                count = parse_review_count(card.get("评论数"))
            count_int = int(count) if count is not None else None
            if rating is not None:
                ratings.append((rating, Decimal(str(count_int or 1))))
            if count_int is not None:
                counts.append(count_int)
            hist = detail.get("histogram") or {}
            parsed_hist: dict[int, Decimal] = {}
            for key, value in hist.items():
                try:
                    parsed_hist[int(str(key).strip().rstrip("星"))] = Decimal(str(value))
                except (TypeError, ValueError):
                    continue
            if parsed_hist:
                hist_rows.append((parsed_hist, Decimal(str(count_int or 1))))
            summary = (detail.get("customers_say") or "").strip()
            if summary:
                summaries.append((asin, summary))

        distribution: dict[str, str] = {}
        sentiment: dict[str, str] | None = None
        if hist_rows:
            weight_sum = sum((w for _, w in hist_rows), Decimal("0"))
            weighted: dict[int, Decimal] = {}
            for star in range(1, 6):
                total = sum((h.get(star, Decimal("0")) * w for h, w in hist_rows), Decimal("0"))
                weighted[star] = quantize_cent(total / weight_sum) if weight_sum > 0 else Decimal("0")
            distribution = {f"{star}星": str(weighted[star]) for star in (5, 4, 3, 2, 1)}
            positive = quantize_cent(weighted[5] + weighted[4])
            neutral = quantize_cent(weighted[3])
            negative = quantize_cent(weighted[2] + weighted[1])
            sentiment = {"positive": str(positive), "neutral": str(neutral), "negative": str(negative)}

        pros, pains, improvements = _extract_review_aspects(summaries)
        if summaries and (pros or pains):
            text_status = "ok"
            text_missing = None
        elif summaries:
            text_status = "partial"
            text_missing = "Amazon Customers say 摘要存在，但未命中预设好评/差评关键词词典（不生成泛化结论）"
        else:
            text_status = "degraded"
            text_missing = "抽样商品详情页无 Customers say 评论摘要（可能无评论或页面未展示），文本洞察未生成"

        if ratings:
            weight_sum = sum((w for _, w in ratings), Decimal("0"))
            avg_rating = quantize_cent(sum((r * w for r, w in ratings), Decimal("0")) / weight_sum) if weight_sum > 0 else None
        else:
            avg_rating = None
        data: dict[str, Any] = {
            "avg_rating": str(avg_rating) if avg_rating is not None else None,
            "rating_distribution": distribution,
            "rating_distribution_basis": (
                "抽样商品详情页星级分布（1-5 星百分比，按评论数加权）"
                if distribution else "抽样商品详情页未解析到星级分布"
            ),
            "sentiment": sentiment,
            "sentiment_basis": (
                "基于星级分布的代理指标：4-5 星正面、3 星中性、1-2 星负面（非逐条评论 NLP）"
                if sentiment else None
            ),
            "review_total": sum(counts) if counts else None,
            "review_median": str(quantize_cent(Decimal(str(statistics.median(counts))))) if counts else None,
            "review_samples": len(details_map),
            "detail_coverage": f"{len(details_map)}/{len(products) or len(details_map)}",
            "context_asins": list(context_asins or []),
            "sample_asins": list(details_map.keys()),
            "pros": pros,
            "pains": pains,
            "improvements": improvements,
            "review_summaries": [{"asin": a, "text": t[:400]} for a, t in summaries],
            "text_analysis_status": text_status,
            "text_analysis_missing_reason": text_missing,
            "review_source": "Amazon 商品详情页（星级分布 + Customers say 评论摘要）",
        }
        confidence = "Medium" if (len(details_map) >= 2 and distribution) or len(summaries) >= 2 else "Low"
        return StageResult(
            "review", "ok", confidence, "Amazon 商品详情页（星级分布 + Customers say 摘要）", None, data,
            Evidence(
                "Amazon 商品详情页（星级分布 + Customers say 摘要）",
                f"抽样 {len(details_map)} 个 ASIN；星级分布按评论数加权；"
                f"摘要 {len(summaries)} 条，提取好评点 {len(pros)} / 痛点 {len(pains)}；"
                "文本来自 Amazon 评论摘要而非逐条评论",
                confidence,
            ),
        )

    # 未取得商品详情时的回退：仅用搜索卡片的商品评分与评论数量（文本洞察降级）
    if not products:
        return degraded_stage(
            "review", "评论分析无数据来源：搜索结果为空，且无评论文本数据源",
            empty_data={
                "avg_rating": None, "rating_distribution": {}, "review_total": None,
                "review_median": None, "review_samples": 0, "context_asins": list(context_asins or []),
                **empty_text,
            },
            source="Amazon 搜索结果页",
        )
    ratings = [r for r in (parse_rating(x.get("评分")) for x in products) if r is not None]
    counts = [parse_review_count(x.get("评论数")) for x in products]
    counts = [c for c in counts if c is not None]
    buckets = {"4.5-5.0": 0, "3.5-4.49": 0, "2.5-3.49": 0, "<2.5": 0}
    for r in ratings:
        if r >= Decimal("4.5"):
            buckets["4.5-5.0"] += 1
        elif r >= Decimal("3.5"):
            buckets["3.5-4.49"] += 1
        elif r >= Decimal("2.5"):
            buckets["2.5-3.49"] += 1
        else:
            buckets["<2.5"] += 1
    data: dict[str, Any] = {
        "avg_rating": str(quantize_cent(sum(ratings) / Decimal(len(ratings)))) if ratings else None,
        "rating_distribution": buckets,
        "rating_distribution_basis": "按搜索卡片商品评分分桶（商品评分，非评论星级分布）",
        "review_total": sum(counts) if counts else None,
        "review_median": (str(quantize_cent(Decimal(str(statistics.median(counts)))))
                          if counts else None),
        "review_samples": len(counts),
        "context_asins": list(context_asins or []),
        "sample_asins": [p.get("ASIN") for p in products if p.get("ASIN")],
        **empty_text,
    }
    confidence = "Medium" if len(ratings) >= 10 else "Low"
    return StageResult(
        "review", "ok", confidence, "Amazon 搜索结果页", None, data,
        Evidence("Amazon 搜索结果页",
                 f"聚合 {len(products)} 个卡片的商品评分与评论数量（评论总计 {data['review_total']}）；"
                 "未抓取评论文本，情感/卖点/痛点/改进建议未生成", confidence),
    )


def _keyword_competition(word_count: int) -> str:
    if word_count >= 5:
        return "low"
    if word_count >= 3:
        return "medium"
    return "high"


def analyze_keywords(
    suggestions: Sequence[str],
    seed_keyword: str = "",
    *,
    max_keywords: int = 20,
    source: str | None = None,
) -> StageResult:
    """关键词研究：基于 Amazon 联想词 + 词数启发式（FR-009）。

    - 竞争度：词数 >=5 低、>=3 中、其余高；
    - 搜索量与建议 CPC 为估算（Amazon Autocomplete 不提供真实搜索量/CPC），逐项标注；
    - 无联想词时由 Agent 显式降级，不用预设扩展词替代真实数据。
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in suggestions:
        kw = " ".join(str(raw or "").split())
        if not kw:
            continue
        key = kw.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(kw)
        if len(cleaned) >= max_keywords:
            break
    src = source or "Amazon Autocomplete"
    if not cleaned:
        return degraded_stage(
            "keyword", "未获取到 Amazon 联想词",
            empty_data={"keywords": [], "keyword_count": 0,
                        "groups": {"core": [], "long_tail": [], "low_competition": []}},
            source=src,
        )

    keywords: list[dict[str, Any]] = []
    groups: dict[str, list[str]] = {"core": [], "long_tail": [], "low_competition": []}
    seed_norm = (seed_keyword or "").strip().lower()
    for rank, kw in enumerate(cleaned, 1):
        word_count = len(kw.split())
        competition = _keyword_competition(word_count)
        is_long_tail = word_count >= 4
        search_volume_est = max(100, int(round(5000 / (rank ** 0.7), -1)))
        suggested_cpc = KEYWORD_COMPETITION_CPC_USD[competition]
        keywords.append({
            "keyword": kw,
            "word_count": word_count,
            "search_volume": search_volume_est,
            "search_volume_is_estimate": True,
            "search_volume_basis": "基于 Amazon 联想词顺位估算（非平台真实搜索量）",
            "competition_level": competition,
            "competition_basis": "按词数启发式：>=5 词低竞争 / >=3 词中等 / 其余高竞争",
            "suggested_cpc": suggested_cpc,
            "suggested_cpc_currency": "USD",
            "cpc_basis": "按竞争度启发式估算，非广告平台实时 CPC",
            "is_long_tail": is_long_tail,
        })
        if kw.lower() == seed_norm or word_count <= 2:
            groups["core"].append(kw)
        if is_long_tail:
            groups["long_tail"].append(kw)
        if competition == "low":
            groups["low_competition"].append(kw)

    confidence = "Medium" if len(keywords) >= 5 else "Low"
    data = {
        "seed_keyword": seed_keyword,
        "keyword_count": len(keywords),
        "keywords": keywords,
        "groups": groups,
        "source_note": "Amazon 搜索建议（Autocomplete）实时联想词",
        "estimate_note": "搜索量、竞争度与建议 CPC 均为估算/启发式指标，用于筛选方向，投放前需以广告平台数据复核",
    }
    return StageResult(
        "keyword", "ok", confidence, src, None, data,
        Evidence(
            src,
            f"联想词 {len(cleaned)} 个；核心 {len(groups['core'])} / 长尾 {len(groups['long_tail'])} / "
            f"低竞争 {len(groups['low_competition'])}；竞争度按词数估算，搜索量与 CPC 为估算",
            confidence,
        ),
    )


def analyze_suppliers(
    offers: Sequence[Mapping[str, Any]],
    *,
    keyword: str,
    max_price_cny: Decimal | str | None = None,
    max_moq: int | None = None,
) -> StageResult:
    """供应商寻源：1688 频道页报价归一化、过滤与按价格升序（FR-011）。"""
    filters = {
        "max_price_cny": str(max_price_cny) if max_price_cny not in (None, "") else None,
        "max_moq": int(max_moq) if max_moq not in (None, "") else None,
    }
    if not offers:
        return degraded_stage(
            "supplier", "1688 频道页未返回可用报价与供应商（可能无该类目或触发风控）",
            empty_data={"suppliers": [], "supplier_count": 0, "price_range": None,
                        "platform": "1688", "filters": filters},
            source="1688 频道页",
        )
    price_limit = to_decimal(max_price_cny) if filters["max_price_cny"] else None
    rows: list[dict[str, Any]] = []
    for raw in offers:
        row = dict(raw)
        price = to_decimal(row["price"]) if row.get("price") not in (None, "") else None
        moq = row.get("min_order_qty")
        if price_limit is not None and (price is None or price > price_limit):
            continue
        if filters["max_moq"] is not None and (moq is None or int(moq) > filters["max_moq"]):
            continue
        row["price"] = str(quantize_cent(price)) if price is not None else None
        rows.append(row)
    rows.sort(key=lambda r: (r["price"] is None, to_decimal(r["price"]) if r["price"] is not None else Decimal("0"), str(r.get("link") or "")))

    prices = [to_decimal(r["price"]) for r in rows if r.get("price") is not None]
    moqs = [int(r["min_order_qty"]) for r in rows if r.get("min_order_qty") is not None]
    filtered_out = len(offers) - len(rows)
    data = {
        "platform": "1688",
        "keyword": keyword,
        "total_fetched": len(offers),
        "supplier_count": len(rows),
        "filtered_out": filtered_out,
        "filters": filters,
        "price_range": [str(min(prices)), str(max(prices))] if prices else None,
        "median_price": str(quantize_cent(Decimal(str(statistics.median([float(p) for p in prices]))))) if prices else None,
        "median_moq": (int(statistics.median(moqs)) if moqs else None),
        "price_currency": "CNY",
        "suppliers": rows,
        "field_gaps": "1688 频道页不返回店铺评分、营收与联系方式，统一为 null，不编造",
        "filter_note": (
            f"按价格≤¥{filters['max_price_cny']} / 起订量≤{filters['max_moq']} 过滤，筛除 {filtered_out} 条"
            if filtered_out and (filters["max_price_cny"] or filters["max_moq"]) else None
        ),
        "note": "候选供应商仅来自 1688 频道页报价，按价格升序；不代表资质、样品、质量或交期审核通过",
    }
    confidence = "Medium" if len(rows) >= 3 else "Low"
    return StageResult(
        "supplier", "ok", confidence, "1688 频道页", None, data,
        Evidence(
            "1688 频道页",
            f"解析 {len(offers)} 条报价，过滤后 {len(rows)} 家；"
            f"报价区间 {data['price_range']}；按价格升序；店铺评分/营收/联系方式缺失标 null",
            confidence,
        ),
    )


def _match_bsr_rank(name: str, bsr: Sequence[Mapping[str, Any]]) -> int | None:
    target = name.lower()
    for item in bsr:
        cat = str(item.get("category") or "").lower()
        if cat == target and item.get("rank"):
            return int(item["rank"])
    for item in bsr:
        cat = str(item.get("category") or "").lower()
        if cat and item.get("rank") and (target in cat or cat in target):
            return int(item["rank"])
    return None


def build_category_tree(
    detail: Mapping[str, Any] | None,
    *,
    keyword: str,
    marketplace: str,
    total_results: int | None = None,
) -> StageResult:
    """类目穿透：以商品详情页面包屑构造根→末级类目链，附 BSR 观察值与规模代理。"""
    breadcrumbs = list((detail or {}).get("breadcrumbs") or [])
    if not breadcrumbs:
        return degraded_stage(
            "category", "未获取到商品详情页面包屑（详情页失败/验证码或页面无类目导航），无法定位类目树",
            empty_data={"category_tree": [], "node_count": 0, "bsr_baseline": None,
                        "category_size_estimate": None},
            source="Amazon 商品详情页面包屑",
        )
    bsr = list((detail or {}).get("bsr") or [])
    node: dict[str, Any] | None = None
    total = len(breadcrumbs)
    for idx in range(total - 1, -1, -1):
        bc = breadcrumbs[idx]
        name = str(bc.get("name") or "").strip()
        level = idx + 1
        node = {
            "name": name,
            "node_id": str(bc.get("node_id") or ""),
            "level": level,
            "bsr_baseline": _match_bsr_rank(name, bsr),
            "category_size_estimate": int(total_results) if (idx == total - 1 and total_results is not None) else None,
            "children": [node] if node is not None else [],
        }
    root = node
    data = {
        "category_tree": [root],
        "node_count": total,
        "path": [str(bc.get("name") or "") for bc in breadcrumbs],
        "bsr_baseline": bsr[0] if bsr else None,
        "bsr_observations": bsr,
        "category_size_estimate": int(total_results) if total_results is not None else None,
        "size_basis": (
            "以 Amazon 关键词搜索结果总数（约数）作类目规模代理，非类目 SKU 精确数"
            if total_results is not None else "未取得搜索结果总数，类目规模留空"
        ),
        "note": "类目链来自抽样商品详情页面包屑；BSR 基准为样本商品在该类目的排名观察值；类目规模为估算",
    }
    confidence = "Medium" if (total >= 2 and (bsr or total_results is not None)) else "Low"
    return StageResult(
        "category", "ok", confidence, "Amazon 商品详情页面包屑", None, data,
        Evidence(
            "Amazon 商品详情页面包屑",
            f"类目路径 {' › '.join(data['path'])}；BSR 基准 "
            f"{data['bsr_baseline']}；类目规模代理 {total_results if total_results is not None else '未知'}",
            confidence,
        ),
    )


def analyze_trend(trend_payload: Mapping[str, Any] | None, *, error: str | None = None) -> StageResult:
    """趋势分析：Google Trends 成功则保留原指标；失败返回 stable + Low（不视为已证实稳定）。"""
    if not trend_payload:
        return degraded_stage(
            "trend", error or "Google Trends 数据不可获取（未安装/429/网络异常）",
            empty_data={"direction": "stable", "growth": None, "peak_months": [], "series": []},
            source="Google Trends",
        )
    data = {
        "direction": trend_payload.get("direction"),
        "growth": trend_payload.get("growth"),
        "yoy_growth": trend_payload.get("yoy_growth"),
        "peak_months": trend_payload.get("peak_months", []),
        "series": trend_payload.get("data", []),
        "formula": trend_payload.get("formula"),
        "evidence": trend_payload.get("evidence"),
        "note": "相对热度指数，不等同于销售额；前后半段均值 ±10% 判方向",
    }
    return StageResult(
        "trend", "ok", trend_payload.get("confidence", "Medium"),
        trend_payload.get("source", "Google Trends"), None, data,
        Evidence(trend_payload.get("source", "Google Trends"),
                 f'{data["formula"]}；方向 {data["direction"]}', trend_payload.get("confidence", "Medium"),
                 trend_payload.get("data_timestamp", _now())),
    )


def compute_profit(
    assumptions: Mapping[str, Any] | None = None,
    *,
    target_margin_pct: Decimal | str = "25",
) -> StageResult:
    """内置可配置规则表利润测算；利润率低于目标线时 status=aborted。"""
    cfg = {**DEFAULT_PROFIT_ASSUMPTIONS, **(assumptions or {})}
    price = to_decimal(cfg["price_usd"])
    cost = to_decimal(cfg["unit_cost_usd"])
    commission = max(quantize_cent(price * to_decimal(cfg["commission_rate_pct"]) / Decimal(100)),
                     to_decimal(cfg["commission_min_usd"]))
    tier = str(cfg["size_tier"])
    if tier not in FBA_FEE_BY_TIER:
        raise ValueError(f"未知尺寸档位: {tier}（允许 {list(FBA_FEE_BY_TIER)}）")
    fba_fee = to_decimal(FBA_FEE_BY_TIER[tier])
    storage = to_decimal(cfg["storage_usd"])
    freight = to_decimal(cfg["freight_usd"])
    tariff = quantize_cent((cost + freight) * to_decimal(cfg["tariff_rate_pct"]) / Decimal(100))
    total_fee = quantize_cent(commission + fba_fee + storage + freight + tariff)
    net = quantize_cent(price - cost - total_fee)
    margin = quantize_cent(net / price * Decimal(100)) if price != 0 else None
    target = to_decimal(target_margin_pct)
    below_target = margin is not None and margin < target
    data = {
        "assumptions": cfg,
        "commission_usd": str(commission),
        "fba_fulfillment_usd": str(fba_fee),
        "storage_usd": str(storage),
        "freight_usd": str(freight),
        "tariff_usd": str(tariff),
        "total_fee_usd": str(total_fee),
        "net_profit_usd": str(net),
        "margin_pct": str(margin) if margin is not None else None,
        "target_margin_pct": str(target),
        "below_target": below_target,
        "fee_rule_source": "内置可配置规则表（佣金 15%/最低 $0.30，FBA 按尺寸档位查表）",
    }
    return StageResult(
        "profit", "aborted" if below_target else "ok", "Medium", "内置可配置费用规则表", None, data,
        Evidence("内置可配置费用规则表",
                 f"售价 ${price} − 成本 ${cost} − 费用 ${total_fee} = 净利润 ${net}（利润率 {margin}%）；低于目标 {target}% 则提前终止",
                 "Medium"),
    )


def should_abort_on_trend(result: StageResult) -> bool:
    return result.data.get("direction") == "down"


def should_abort_on_profit(result: StageResult) -> bool:
    return bool(result.data.get("below_target"))


def score_product(
    dimensions: Mapping[str, Decimal | str | int | None],
    *,
    grades: Mapping[str, tuple[int, str]] | None = None,
) -> StageResult:
    """五维加权评分；缺失维度排除分母并标注覆盖度，不按 0 分计。"""
    grade_map = grades or {
        "A": (80, "强烈推荐"), "B": (65, "推荐"), "C": (50, "谨慎"), "D": (0, "不建议"),
    }
    known = {k: to_decimal(v) for k, v in dimensions.items() if v is not None and k in WEIGHTS}
    missing = [k for k in WEIGHTS if k not in known]
    weight_sum = sum((WEIGHTS[k] for k in known), Decimal("0"))
    total = (
        quantize_cent(sum((WEIGHTS[k] * known[k] for k in known), Decimal("0")) / weight_sum)
        if weight_sum > 0 else None
    )
    grade, action = "D", "abandon"
    action_labels = {"go": "建议进入", "caution": "谨慎评估", "abandon": "建议放弃"}
    if total is not None:
        for letter, (threshold, _) in sorted(grade_map.items(), key=lambda kv: -kv[1][0]):
            if total >= Decimal(threshold):
                grade = letter
                break
        action = {"A": "go", "B": "go", "C": "caution", "D": "abandon"}[grade]
    data = {
        "total_score": str(total) if total is not None else None,
        "grade": grade,
        "action": action,
        "action_label": action_labels[action],
        "weights": {k: str(v) for k, v in WEIGHTS.items()},
        "dimension_scores": {k: str(known[k]) if k in known else None for k in WEIGHTS},
        "covered_dimensions": len(known),
        "total_dimensions": len(WEIGHTS),
        "missing_dimensions": [DIMENSION_LABELS[k] for k in missing],
        "coverage_note": (
            f"仅覆盖 {len(known)}/{len(WEIGHTS)} 维度；缺失维度已排除分母，未按 0 分计"
            if missing else "覆盖全部 5 个维度"
        ),
        "grade_label": grade_map[grade][1],
    }
    confidence = "Medium" if len(known) >= 4 else "Low"
    return StageResult(
        "score", "ok", confidence, "五维加权评分模型", None, data,
        Evidence("五维加权评分模型",
                 f"总分 {total}（{data['coverage_note']}）→ {grade} / {action_labels[action]}", confidence),
    )


def _supply_dimension_score(
    supplier: StageResult | None,
    *,
    unit_cost_usd: Decimal | str | None,
    fx_cny_per_usd: Decimal | str,
) -> Decimal | None:
    """供应链维度：1688 报价可得性、价格 vs 计划成本、起订量、候选数量。"""
    if supplier is None or supplier.status != "ok":
        return None
    rows = supplier.data.get("suppliers") or []
    if not rows:
        return Decimal("20")
    parts: list[tuple[Decimal, Decimal]] = [(Decimal("15"), Decimal("15"))]  # 有真实报价与供应商
    count = len(rows)
    count_points = Decimal("20") if count >= 8 else Decimal("14") if count >= 4 else Decimal("8")
    parts.append((Decimal("20"), count_points))
    moqs = [Decimal(str(r["min_order_qty"])) for r in rows if r.get("min_order_qty") is not None]
    if moqs:
        median_moq = Decimal(str(statistics.median([float(m) for m in moqs])))
        moq_points = (Decimal("30") if median_moq <= 10 else Decimal("24") if median_moq <= 50
                      else Decimal("15") if median_moq <= 200 else Decimal("5"))
        parts.append((Decimal("30"), moq_points))
    prices = [to_decimal(r["price"]) for r in rows if r.get("price") not in (None, "")]
    if prices and unit_cost_usd not in (None, "") and to_decimal(unit_cost_usd) >= 0:
        planned_cny = to_decimal(unit_cost_usd) * to_decimal(fx_cny_per_usd)
        median_price = Decimal(str(statistics.median([float(p) for p in prices])))
        if planned_cny > 0:
            price_points = (Decimal("35") if median_price <= planned_cny
                            else Decimal("20") if median_price <= planned_cny * Decimal("1.3")
                            else Decimal("6"))
            parts.append((Decimal("35"), price_points))
    weight_sum = sum((w for w, _ in parts), Decimal("0"))
    point_sum = sum((p for _, p in parts), Decimal("0"))
    if weight_sum <= 0:
        return None
    return quantize_cent(point_sum / weight_sum * Decimal("100"))


def derive_dimension_scores(
    market: StageResult, trend: StageResult, competitor: StageResult, profit: StageResult,
    *,
    supplier: StageResult | None = None,
    unit_cost_usd: Decimal | str | None = None,
    fx_cny_per_usd: Decimal | str = "7.1",
) -> dict[str, Decimal | None]:
    """从前面阶段结果确定性推导五维分数；无证据维度返回 None，不臆造。"""
    demand: Decimal | None = None
    if market.status == "ok":
        m = market.data.get("review_stats") or {}
        median = to_decimal(m["median"]) if m.get("median") is not None else None
        if median is not None:
            demand = Decimal("85") if median >= 1000 else (
                Decimal("70") if median >= 300 else (Decimal("55") if median >= 50 else Decimal("40"))
            )
    trend_score: Decimal | None = None
    if trend.status == "ok":
        trend_score = {"up": Decimal("85"), "stable": Decimal("60"), "down": Decimal("25")}.get(
            trend.data.get("direction")
        )
    competition: Decimal | None = None
    if competitor.status == "ok" and competitor.data.get("price_range"):
        conc = to_decimal(market.data["brand_concentration"]) if market.status == "ok" and market.data.get("brand_concentration") else None
        if conc is not None:
            competition = Decimal("80") if conc < 35 else (Decimal("65") if conc < 60 else Decimal("45"))
    profit_score: Decimal | None = None
    if profit.status in ("ok", "aborted") and profit.data.get("margin_pct") is not None:
        margin = to_decimal(profit.data["margin_pct"])
        profit_score = (
            Decimal("90") if margin >= 30 else Decimal("80") if margin >= 25
            else Decimal("60") if margin >= 15 else Decimal("35") if margin >= 0 else Decimal("10")
        )
    supply_score = _supply_dimension_score(
        supplier, unit_cost_usd=unit_cost_usd, fx_cny_per_usd=fx_cny_per_usd
    )
    return {"demand": demand, "trend": trend_score, "competition": competition,
            "profit": profit_score, "supply": supply_score}


def build_research_report(
    *,
    keyword: str,
    marketplace: str,
    stages: Sequence[StageResult],
    aborted_reason: str | None = None,
) -> str:
    """FR-013：Markdown 报告，每个结论附来源/证据/置信度/更新时间四字段表。"""
    lines = [
        f"# 选品调研报告：{keyword}（{marketplace}）",
        "",
        f"生成时间：{_now()}",
        "",
        "## 执行摘要",
        "",
        f"- 阶段执行：{len(stages)}/9；显式降级：{sum(1 for s in stages if s.degraded)}；"
        f"提前终止：{'是（' + aborted_reason + '）' if aborted_reason else '否'}",
        "- 本报告结果用于候选品筛选，不能替代真实销量、供应商资质、物流税费与合规核验。",
        "",
        "## 结论与证据表",
        "| 阶段 | 结论摘要 | 来源 | 证据 | 置信度 | 数据更新时间 |",
        "|---|---|---|---|---|---|",
    ]
    for s in stages:
        summary = s.missing_reason or _stage_summary(s)
        ev = s.evidence
        lines.append(
            f"| {STAGE_LABELS.get(s.stage, s.stage)} | {summary} | {ev.source} | {ev.evidence} | "
            f"{ev.confidence} | {ev.updated_at} |"
        )
    profit = next((s for s in stages if s.stage == "profit" and s.status in ("ok", "aborted")), None)
    if profit and profit.data.get("assumptions"):
        a = profit.data["assumptions"]
        target = profit.data.get("target_margin_pct")
        lines += [
            "",
            "## 关键假设（利润测算）",
            "",
            f"- 售价 ${a.get('price_usd')}、采购成本 ${a.get('unit_cost_usd')}、FBA 档位 {a.get('size_tier')}、"
            f"头程运费 ${a.get('freight_usd')}、关税 {a.get('tariff_rate_pct')}%、"
            f"平台佣金 {a.get('commission_rate_pct')}%（最低 ${a.get('commission_min_usd')}）、"
            f"仓储 ${a.get('storage_usd')}；目标利润率 {target}%。",
            "- 以上为输入假设或内置费用规则表，并非平台实时费率；正式决策前需用准确尺寸、物流、税费与有效报价复核。",
        ]
    missing = [STAGE_LABELS[s.stage] for s in stages if s.degraded]
    partial = [
        f"{STAGE_LABELS[s.stage]}（缺：{s.data.get('text_analysis_missing_reason') or '部分字段未接入'}）"
        for s in stages
        if not s.degraded and s.status == "ok" and s.data.get("text_analysis_status") in ("degraded", "partial")
    ]
    if missing or partial:
        lines += ["", "## 待补数据清单", ""]
        lines += [f"- {name}：未取得可用数据，已显式降级，不参与评分" for name in missing]
        lines += [f"- {name}" for name in partial]
    return "\n".join(lines)


def _stage_summary(result: StageResult) -> str:
    d = result.data
    if result.stage == "market_overview":
        conc = d.get("brand_concentration")
        total = d.get("total_results")
        return (f"样本 {d.get('sample_size', 0)} 条"
                + (f"（搜索总数约 {total}）" if total is not None else "")
                + f"；Top3 品牌集中度 {conc + '%' if conc is not None else '未知'}")
    if result.stage == "review":
        if d.get("sentiment"):
            return (f"评分均值 {d.get('avg_rating')}；星级分布 5星 {d['rating_distribution'].get('5星')}%；"
                    f"好评点 {len(d.get('pros') or [])} / 痛点 {len(d.get('pains') or [])}（摘要 {len(d.get('review_summaries') or [])} 条）")
        return (f"商品评分均值 {d.get('avg_rating')}；评论样本 {d.get('review_samples')} 个、"
                f"评论总计 {d.get('review_total')}；仅评分/评论数概况，缺评论文本")
    if result.stage == "trend":
        return f"方向 {d.get('direction')}（{d.get('growth')}%）"
    if result.stage == "category":
        path = " › ".join(d.get("path") or [])
        return f"类目路径 {path}；BSR 基准 {d.get('bsr_baseline')}；规模代理 {d.get('category_size_estimate')}"
    if result.stage == "competitor":
        return (f"竞品 {d.get('competitor_count', 0)} 个；详情覆盖 {d.get('detail_coverage', '0/0')}；"
                f"价格区间 {d.get('price_range')}")
    if result.stage == "keyword":
        g = d.get("groups") or {}
        return (f"关键词 {d.get('keyword_count', 0)} 个；核心 {len(g.get('core', []))} / "
                f"长尾 {len(g.get('long_tail', []))} / 低竞争 {len(g.get('low_competition', []))}；"
                "搜索量与 CPC 为估算")
    if result.stage == "profit":
        return f"净利润 ${d.get('net_profit_usd')}；利润率 {d.get('margin_pct')}%"
    if result.stage == "supplier":
        return f"1688 候选 {d.get('supplier_count', 0)} 家；报价区间 {d.get('price_range')}（CNY，按价格升序）"
    if result.stage == "score":
        return f"总分 {d.get('total_score')}（{d.get('grade')}/{d.get('action_label') or d.get('action')}）；{d.get('coverage_note')}"
    return f"状态 {result.status}"
