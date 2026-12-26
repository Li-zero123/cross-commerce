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
# FR-009：建议词不可获取时的预设扩展词兜底（明确标注为非实时搜索建议）
PRESET_KEYWORD_SUFFIXES_EN: tuple[str, ...] = (
    "filter", "stainless steel", "quiet", "for cats", "replacement",
    "large capacity", "automatic", "portable", "for dogs", "with led",
)
PRESET_KEYWORD_SUFFIXES_ZH: tuple[str, ...] = (
    "过滤器", "静音", "不锈钢", "自动循环", "大容量",
    "猫咪", "狗狗", "便携", "无线", "智能",
)


def preset_keyword_suggestions(seed_keyword: str, max_keywords: int = 20) -> list[str]:
    """FR-009 兜底：Amazon 联想词不可用时按种子词生成预设扩展词（非实时数据，调用方须标注）。"""
    seed = " ".join(str(seed_keyword or "").split())
    if not seed or max_keywords <= 0:
        return []
    zh = bool(re.search(r"[\u4e00-\u9fff]", seed))
    suffixes = PRESET_KEYWORD_SUFFIXES_ZH if zh else PRESET_KEYWORD_SUFFIXES_EN
    out: list[str] = [seed]
    seen = {seed.lower()}
    for suffix in suffixes:
        if suffix.lower() in seed.lower():
            continue
        candidate = f"{seed} {suffix}"
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(candidate)
        if len(out) >= max_keywords:
            break
    return out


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


def _normalize_collected_reviews(reviews: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in reviews or []:
        if not isinstance(raw, Mapping):
            continue
        rating = parse_rating(raw.get("rating"))
        title = str(raw.get("title") or "").strip()
        body = str(raw.get("text") or raw.get("body") or "").strip()
        full_text = " ".join(x for x in (title, body) if x)
        if not full_text and rating is None:
            continue
        item = {
            "asin": str(raw.get("asin") or ""),
            "rating": rating,
            "title": title[:200],
            "text": body[:800],
            "date": raw.get("date"),
            "verified": raw.get("verified"),
            "helpful": raw.get("helpful"),
            "full_text": full_text[:1000],
        }
        for extra_key in ("sku", "platform", "store_name", "review_id", "visibility"):
            value = raw.get(extra_key)
            if value not in (None, ""):
                item[extra_key] = str(value)
        out.append(item)
    return out


def _sentiment_from_star_list(stars: Sequence[Decimal]) -> dict[str, str] | None:
    if not stars:
        return None
    n = Decimal(len(stars))
    positive = Decimal(sum(1 for s in stars if s >= 4))
    neutral = Decimal(sum(1 for s in stars if s == 3))
    negative = Decimal(sum(1 for s in stars if s < 3))
    return {
        "positive": str(quantize_cent(positive / n * 100)),
        "neutral": str(quantize_cent(neutral / n * 100)),
        "negative": str(quantize_cent(negative / n * 100)),
    }


def _distribution_from_star_list(stars: Sequence[Decimal]) -> dict[str, str]:
    if not stars:
        return {}
    n = Decimal(len(stars))
    return {
        f"{star}星": str(quantize_cent(Decimal(sum(1 for s in stars if int(s) == star)) / n * 100))
        for star in (5, 4, 3, 2, 1)
    }


def _extract_review_aspects_from_reviews(
    reviews: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """FR-008：对实际抓取的逐条评论文本做词典匹配（卖点/痛点/改进建议）。"""
    pros: list[dict[str, Any]] = []
    for label, keywords in REVIEW_PROS_LEXICON:
        hits: list[str] = []
        review_ids: list[int] = []
        asins: list[str] = []
        for idx, review in enumerate(reviews):
            lower = str(review.get("full_text") or "").lower()
            matched = [k for k in keywords if k in lower]
            if matched:
                hits.append(matched[0])
                review_ids.append(idx)
                if review.get("asin"):
                    asins.append(str(review["asin"]))
        if review_ids:
            pros.append({
                "label": label, "keywords": sorted(set(hits)), "mentions": len(review_ids),
                "asins": sorted(set(asins)), "review_indexes": review_ids,
            })
    pains: list[dict[str, Any]] = []
    for label, keywords, suggestion in REVIEW_PAINS_LEXICON:
        hits = []
        review_ids = []
        asins = []
        for idx, review in enumerate(reviews):
            lower = str(review.get("full_text") or "").lower()
            matched = [k for k in keywords if k in lower]
            if matched:
                hits.append(matched[0])
                review_ids.append(idx)
                if review.get("asin"):
                    asins.append(str(review["asin"]))
        if review_ids:
            pains.append({
                "label": label, "keywords": sorted(set(hits)), "mentions": len(review_ids),
                "asins": sorted(set(asins)), "review_indexes": review_ids, "improvement": suggestion,
            })
    pros.sort(key=lambda x: (-x["mentions"], x["label"]))
    pains.sort(key=lambda x: (-x["mentions"], x["label"]))
    improvements = [
        f"针对「{p['label']}」：{p['improvement']}（{p['mentions']} 条实际评论提及）" for p in pains
    ]
    return pros, pains, improvements


def _review_serializable(review: Mapping[str, Any]) -> dict[str, Any]:
    out = {
        "asin": review.get("asin"),
        "rating": str(review["rating"]) if review.get("rating") is not None else None,
        "title": review.get("title"),
        "text": str(review.get("text") or "")[:500],
        "date": review.get("date"),
        "verified": review.get("verified"),
        "helpful": review.get("helpful"),
    }
    for extra_key in ("sku", "platform", "store_name", "review_id"):
        if review.get(extra_key) not in (None, ""):
            out[extra_key] = review.get(extra_key)
    return out


def analyze_reviews(
    products: Sequence[Mapping[str, Any]],
    *,
    context_asins: Sequence[str] | None = None,
    details: Mapping[str, Mapping[str, Any]] | None = None,
    collected_reviews: Sequence[Mapping[str, Any]] | None = None,
    review_fetch_note: str | None = None,
    review_fetch_attempted: bool = False,
    collected_review_source: str | None = None,
) -> StageResult:
    """评论分析（FR-008）：优先实际取得的逐条评论（星级 + 文本词典匹配）。

    - 实际评论可用：情感按逐条评论星级汇总，卖点/痛点/改进建议按评论文本词典匹配；
      数据源可为 ERP customer-voice（collected_review_source 标注）或公开评论抓取；
    - 逐条评论未取得（登录/风控拦截、未配置抓取源或页面无评论）：回退抽样详情页星级分布 +
      Amazon「Customers say」摘要，并显式标注「非逐条评论」与拦截/失败原因；
    - 无任何评论数据：返回空结构与 Low 置信度（不编造）。
    """
    actual = _normalize_collected_reviews(collected_reviews)
    actual_ok = bool(actual)
    note = (review_fetch_note or "").strip() or None
    review_text_status = "ok" if actual_ok else ("blocked" if review_fetch_attempted else "unavailable")
    fetch_fields: dict[str, Any] = {
        "review_fetch_attempted": bool(review_fetch_attempted),
        "review_text_status": review_text_status,
        "review_fetch_note": note,
        "collected_review_count": len(actual),
        "collected_reviews": [_review_serializable(r) for r in actual],
    }
    empty_text = {
        "sentiment": None, "pros": [], "pains": [], "improvements": [],
        "text_analysis_status": "degraded",
        "text_analysis_missing_reason": "无评论文本数据源：情感比例、高频卖点、痛点与改进建议未生成",
    }
    details_map = {k: v for k, v in (details or {}).items() if v}
    if details_map or actual_ok:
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

        actual_stars = [r["rating"] for r in actual if r.get("rating") is not None]
        distribution: dict[str, str] = {}
        distribution_basis = "抽样商品详情页未解析到星级分布"
        sentiment: dict[str, str] | None = None
        sentiment_basis: str | None = None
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
            distribution_basis = "抽样商品详情页星级分布（1-5 星百分比，按评论数加权）"
            sentiment_basis = (
                "基于星级分布的代理指标：4-5 星正面、3 星中性、1-2 星负面"
                + ("；逐条评论样例已抓取，比例仍按整体星级分布加权" if actual_ok else "（非逐条评论 NLP）")
            )
        elif actual_stars:
            distribution = _distribution_from_star_list(actual_stars)
            sentiment = _sentiment_from_star_list(actual_stars)
            distribution_basis = f"实际抓取公开评论星级分布（{len(actual_stars)} 条）"
            sentiment_basis = f"基于实际抓取公开评论的星级（{len(actual_stars)} 条：4-5 星正面、3 星中性、1-2 星负面）"

        if actual_ok:
            pros, pains, improvements = _extract_review_aspects_from_reviews(actual)
            custom_source = (collected_review_source or "").strip()
            if custom_source:
                text_basis = f"{custom_source} {len(actual)} 条（星级 + 评论文本关键词词典匹配）"
                review_source = custom_source
                source_label = (
                    f"Amazon 商品详情页（星级分布）+ {custom_source}" if details_map else custom_source
                )
            else:
                text_basis = f"实际抓取公开评论 {len(actual)} 条（星级 + 评论文本关键词词典匹配）"
                review_source = "Amazon 公开评论页（逐条评论）"
                source_label = "Amazon 商品详情页（星级分布）+ 公开评论页（逐条评论）"
            if pros or pains:
                text_status = "ok"
                text_missing = None
            else:
                text_status = "partial"
                text_missing = (
                    f"{custom_source or '实际抓取的公开评论'}存在，但未命中预设好评/差评关键词词典（不生成泛化结论）"
                )
        else:
            pros, pains, improvements = _extract_review_aspects(summaries)
            text_basis = "Amazon Customers say 摘要关键词匹配（非逐条评论）"
            if summaries and (pros or pains):
                text_status = "ok"
                text_missing = None
            elif summaries:
                text_status = "partial"
                text_missing = "Amazon Customers say 摘要存在，但未命中预设好评/差评关键词词典（不生成泛化结论）"
            else:
                text_status = "degraded"
                text_missing = "抽样商品详情页无 Customers say 评论摘要（可能无评论或页面未展示），文本洞察未生成"
            if text_missing and note:
                text_missing = f"{text_missing}；逐条公开评论未取得：{note}"
            review_source = "Amazon 商品详情页（星级分布 + Customers say 评论摘要）"
            source_label = review_source

        if ratings:
            weight_sum = sum((w for _, w in ratings), Decimal("0"))
            avg_rating = quantize_cent(sum((r * w for r, w in ratings), Decimal("0")) / weight_sum) if weight_sum > 0 else None
        elif actual_stars:
            avg_rating = quantize_cent(sum(actual_stars) / Decimal(len(actual_stars)))
        else:
            avg_rating = None

        actual_asins = sorted({r["asin"] for r in actual if r.get("asin")})
        data: dict[str, Any] = {
            "avg_rating": str(avg_rating) if avg_rating is not None else None,
            "rating_distribution": distribution,
            "rating_distribution_basis": distribution_basis,
            "sentiment": sentiment,
            "sentiment_basis": sentiment_basis,
            "review_total": sum(counts) if counts else None,
            "review_median": str(quantize_cent(Decimal(str(statistics.median(counts))))) if counts else None,
            "review_samples": len(actual) if actual_ok else len(details_map),
            "detail_sample_size": len(details_map),
            "detail_coverage": f"{len(details_map)}/{len(products) or len(details_map) or len(actual)}",
            "context_asins": list(context_asins or []),
            "sample_asins": list(details_map.keys()) or actual_asins,
            "pros": pros,
            "pains": pains,
            "improvements": improvements,
            "review_summaries": [{"asin": a, "text": t[:400]} for a, t in summaries],
            "text_analysis_status": text_status,
            "text_analysis_missing_reason": text_missing,
            "text_analysis_basis": text_basis,
            "review_source": review_source,
            **fetch_fields,
        }
        if actual_ok:
            confidence = "Medium" if len(actual) >= 5 else "Low"
            evidence_text = (
                f"实际逐条评论 {len(actual)} 条（来源：{review_source}；{len(actual_asins)} 个 ASIN/SKU）；"
                f"好评点 {len(pros)} / 痛点 {len(pains)}；"
                + (f"星级分布另取抽样详情页加权" if hist_rows else "星级分布来自实际评论")
            )
        else:
            confidence = "Medium" if (len(details_map) >= 2 and distribution) or len(summaries) >= 2 else "Low"
            evidence_text = (
                f"抽样 {len(details_map)} 个 ASIN；星级分布按评论数加权；"
                f"摘要 {len(summaries)} 条，提取好评点 {len(pros)} / 痛点 {len(pains)}；"
                "文本来自 Amazon 评论摘要而非逐条评论"
                + (f"；逐条评论未取得：{note}" if note else "")
            )
        return StageResult(
            "review", "ok", confidence, source_label, None, data,
            Evidence(source_label, evidence_text, confidence),
        )

    # 未取得商品详情与逐条评论时的回退：仅用搜索卡片的商品评分与评论数量（文本洞察降级）
    if not products:
        return degraded_stage(
            "review", "评论分析无数据来源：搜索结果为空，且无逐条评论数据源",
            empty_data={
                "avg_rating": None, "rating_distribution": {}, "review_total": None,
                "review_median": None, "review_samples": 0, "context_asins": list(context_asins or []),
                **empty_text, **fetch_fields,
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
        **empty_text, **fetch_fields,
    }
    confidence = "Medium" if len(ratings) >= 10 else "Low"
    return StageResult(
        "review", "ok", confidence, "Amazon 搜索结果页", None, data,
        Evidence("Amazon 搜索结果页",
                 f"聚合 {len(products)} 个卡片的商品评分与评论数量（评论总计 {data['review_total']}）；"
                 "未抓取评论文本，情感/卖点/痛点/改进建议未生成"
                 + (f"；逐条评论未取得：{note}" if note else ""), confidence),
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
    fallback: bool = False,
) -> StageResult:
    """关键词研究：基于 Amazon 联想词 + 词数启发式（FR-009）。

    - 竞争度：词数 >=5 低、>=3 中、其余高；
    - 搜索量与建议 CPC 为估算（Amazon Autocomplete 不提供真实搜索量/CPC），逐项标注；
    - 无联想词时由调用方按 FR-009 使用预设扩展词兜底（fallback=True），
      来源与置信度显式标注为「预设扩展词兜底（非实时搜索建议）/Low」。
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
            "keyword", "未获取到 Amazon 联想词且无可用预设扩展词",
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
            "search_volume_basis": (
                "基于预设扩展词顺位估算（非平台真实搜索量；FR-009 兜底词）" if fallback
                else "基于 Amazon 联想词顺位估算（非平台真实搜索量）"
            ),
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

    confidence = "Low" if fallback else ("Medium" if len(keywords) >= 5 else "Low")
    data = {
        "seed_keyword": seed_keyword,
        "keyword_count": len(keywords),
        "keywords": keywords,
        "groups": groups,
        "source_note": (
            "预设扩展词兜底（非实时搜索建议；Amazon 联想词不可获取）" if fallback
            else "Amazon 搜索建议（Autocomplete）实时联想词"
        ),
        "estimate_note": "搜索量、竞争度与建议 CPC 均为估算/启发式指标，用于筛选方向，投放前需以广告平台数据复核"
        + ("；当前关键词为预设扩展词兜底，非实时数据" if fallback else ""),
        "fallback_used": bool(fallback),
        "fallback_note": (
            "FR-009 预设扩展词兜底（非实时）：Amazon 联想词不可获取，以下词为按种子词拼接的预设扩展词，"
            "不代表真实搜索热度或平台建议，仅用于方向参考"
            if fallback else None
        ),
    }
    return StageResult(
        "keyword", "ok", confidence, src, None, data,
        Evidence(
            src,
            f"{'预设扩展词兜底（非实时）' if fallback else '联想词'} {len(cleaned)} 个；"
            f"核心 {len(groups['core'])} / 长尾 {len(groups['long_tail'])} / "
            f"低竞争 {len(groups['low_competition'])}；竞争度按词数估算，搜索量与 CPC 为估算"
            + ("；非实时搜索建议，置信度 Low" if fallback else ""),
            confidence,
        ),
    )


def _normalize_erp_supplier_quotes(
    erp_quotes: Sequence[Mapping[str, Any]],
    *,
    price_limit: Decimal | None,
    max_moq: int | None,
) -> tuple[list[dict[str, Any]], int]:
    """归一化 ERP supplier-quotes 报价并按与 1688 相同的上限条件过滤（价格过滤仅对 CNY 报价生效）。"""
    rows: list[dict[str, Any]] = []
    filtered = 0
    for raw in erp_quotes:
        if not isinstance(raw, Mapping):
            continue
        price = to_decimal(raw.get("unit_price")) if raw.get("unit_price") not in (None, "") else None
        currency = str(raw.get("currency") or "").strip().upper() or "未知"
        moq_raw = raw.get("minimum_quantity")
        moq: int | None
        try:
            moq = int(moq_raw) if moq_raw not in (None, "") else None
        except (TypeError, ValueError):
            moq = None
        if price_limit is not None and currency == "CNY" and (price is None or price > price_limit):
            filtered += 1
            continue
        if max_moq is not None and (moq is None or moq > max_moq):
            filtered += 1
            continue
        lead_raw = raw.get("lead_days")
        try:
            lead_days = int(lead_raw) if lead_raw not in (None, "") else None
        except (TypeError, ValueError):
            lead_days = None
        rows.append({
            "quote_no": str(raw.get("quote_no") or ""),
            "supplier_code": str(raw.get("supplier_code") or "") or None,
            "supplier_name": str(raw.get("supplier_name") or "") or None,
            "sku": str(raw.get("sku") or "") or None,
            "product_name": str(raw.get("product_name") or "") or None,
            "currency": currency,
            "unit_price": str(quantize_cent(price)) if price is not None else None,
            "minimum_quantity": moq,
            "minimum_amount": str(raw.get("minimum_amount")) if raw.get("minimum_amount") not in (None, "") else None,
            "lead_days": lead_days,
            "valid_from": raw.get("valid_from"),
            "valid_to": raw.get("valid_to"),
            "enabled": bool(raw.get("enabled", True)),
            "status": str(raw.get("status") or "") or None,
            "version": raw.get("version"),
            "source": "ERP supplier-quotes",
        })
    status_rank = {"effective": 0, "future": 1, "expired": 2, "disabled": 3}
    rows.sort(key=lambda r: (
        0 if r.get("enabled") else 1,
        status_rank.get(str(r.get("status") or "").lower(), 4),
        0 if r.get("currency") == "CNY" else 1,
        str(r.get("currency") or ""),
        to_decimal(r["unit_price"]) if r.get("unit_price") is not None else Decimal("999999999"),
        str(r.get("quote_no") or ""),
    ))
    return rows, filtered


def analyze_suppliers(
    offers: Sequence[Mapping[str, Any]],
    *,
    keyword: str,
    max_price_cny: Decimal | str | None = None,
    max_moq: int | None = None,
    erp_quotes: Sequence[Mapping[str, Any]] | None = None,
    erp_quote_note: str | None = None,
    erp_quote_error: str | None = None,
) -> StageResult:
    """供应商寻源：1688 频道页报价 + ERP supplier-quotes 已登记报价（FR-011）。

    - 1688：频道页公开报价，归一化、过滤并按价格升序；
    - ERP supplier-quotes：按匹配商品 SKU 读取的已登记报价（含币种、含税单价、起订量、起订金额、交期、
      有效期、版本与状态），保留原币种不换算；同条件过滤（价格过滤仅对 CNY 报价生效）；
    - 两者互相独立列示：ERP 报价不替代 1688 询价，也不代表资质/样品/交期审核通过；Alibaba 国际站仍未接入。
    """
    filters = {
        "max_price_cny": str(max_price_cny) if max_price_cny not in (None, "") else None,
        "max_moq": int(max_moq) if max_moq not in (None, "") else None,
    }
    price_limit = to_decimal(max_price_cny) if filters["max_price_cny"] else None
    erp_raw = [dict(x) for x in (erp_quotes or []) if isinstance(x, Mapping)]
    erp_rows, erp_filtered_out = _normalize_erp_supplier_quotes(
        erp_raw, price_limit=price_limit, max_moq=filters["max_moq"],
    )
    erp_fields = (
        "报价单号 quote_no / 供应商 supplier_name+supplier_code / SKU / 含税单价 unit_price / 币种 / "
        "起订量 minimum_quantity / 起订金额 minimum_amount / 交期 lead_days / 有效期 valid_from~valid_to / "
        "版本 version / 状态 status"
    )
    erp_status_counts: dict[str, int] = {}
    for q in erp_rows:
        status_key = str(q.get("status") or "unknown")
        erp_status_counts[status_key] = erp_status_counts.get(status_key, 0) + 1
    erp_block = {
        "erp_quotes": erp_rows,
        "erp_quote_count": len(erp_rows),
        "erp_quote_total_fetched": len(erp_raw),
        "erp_quote_filtered_out": erp_filtered_out,
        "erp_quote_status_counts": erp_status_counts,
        "erp_quote_effective_count": erp_status_counts.get("effective", 0),
        "erp_quote_fields": erp_fields,
        "erp_quote_note": erp_quote_note,
        "erp_quote_error": erp_quote_error,
        "erp_quote_source": "ERP supplier-quotes",
    }
    unavailable = [{"platform": "Alibaba", "reason": "本期未接入 Alibaba 国际站抓取"}]
    if not offers and not erp_raw:
        reason = "1688 频道页未返回可用报价与供应商（可能无该类目或触发风控）"
        if erp_quote_note:
            reason += f"；ERP 报价：{erp_quote_note}"
        elif erp_quote_error:
            reason += f"；ERP 报价：{erp_quote_error}"
        return degraded_stage(
            "supplier", reason,
            empty_data={
                "suppliers": [], "supplier_count": 0, "price_range": None,
                "platform": "1688", "platforms": ["1688"], "filters": filters,
                "unavailable_platforms": unavailable, **erp_block,
            },
            source="1688 频道页",
        )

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
    has_erp = bool(erp_rows)
    if rows and has_erp:
        source_label = "1688 频道页 + ERP supplier-quotes"
        note = (
            "候选供应商含 1688 频道页报价（按价格升序）与 ERP 已登记供应商报价（supplier-quotes，含交期/有效期/版本，"
            "保留原币种）；两者均不代表资质、样品、质量或交期审核通过；Alibaba 平台本期未接入（FR-011 部分满足）"
        )
    elif has_erp:
        source_label = "ERP supplier-quotes"
        note = (
            "1688 频道页未返回可用报价；仅列示 ERP 已登记供应商报价（supplier-quotes，含交期/有效期/版本，保留原币种）；"
            "不代表资质、样品、质量或交期审核通过；Alibaba 平台本期未接入（FR-011 部分满足）"
        )
    else:
        source_label = "1688 频道页"
        note = (
            "候选供应商仅来自 1688 频道页报价，按价格升序；不代表资质、样品、质量或交期审核通过；"
            "Alibaba 平台本期未接入（FR-011 部分满足）"
        )
    currency_note = None
    if has_erp and price_limit is not None:
        non_cny = sorted({q["currency"] for q in erp_rows if q.get("currency") not in (None, "CNY")})
        if non_cny:
            currency_note = f"价格上限仅对 CNY 报价过滤；ERP 非 CNY 报价（{', '.join(non_cny)}）未按汇率换算，保留列示"
    data = {
        "platform": "1688",
        "platforms": ["1688"],
        "unavailable_platforms": unavailable,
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
        "field_gaps": "1688 频道页不返回店铺评分、营收与联系方式，统一为 null；Alibaba 平台本期未接入，不编造其数据；ERP 报价保留原始字段",
        "filter_note": (
            f"按价格≤¥{filters['max_price_cny']} / 起订量≤{filters['max_moq']} 过滤，筛除 {filtered_out} 条"
            if filtered_out and (filters["max_price_cny"] or filters["max_moq"]) else None
        ),
        "erp_filter_note": (
            f"ERP 报价按相同条件筛除 {erp_filtered_out} 条" if erp_filtered_out else None
        ),
        "currency_note": currency_note,
        "note": note,
        **erp_block,
    }
    if offers and not rows:
        data["empty_after_filter_note"] = (
            "应用筛选条件后无符合条件的 1688 供应商，可放宽价格上限或起订量后重新查询"
            + ("；下方 ERP 已登记报价另表列示" if has_erp else "")
        )
    elif erp_raw and not erp_rows:
        data["empty_after_filter_note"] = "应用筛选条件后无符合条件的 ERP 已登记报价，可放宽价格上限或起订量后重新查询"
    confidence = "Medium" if (len(rows) >= 3 or len(erp_rows) >= 3) else "Low"
    evidence_text = (
        f"1688 解析 {len(offers)} 条报价，过滤后 {len(rows)} 家；报价区间 {data['price_range']}；按价格升序；"
        f"店铺评分/营收/联系方式缺失标 null；ERP supplier-quotes 报价 {len(erp_rows)} 条"
        + (f"（筛除 {erp_filtered_out} 条）" if erp_filtered_out else "")
        + "；Alibaba 平台本期未接入"
    )
    return StageResult(
        "supplier", "ok", confidence, source_label, None, data,
        Evidence(source_label, evidence_text, confidence),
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
    coverage_weight_pct = (
        (weight_sum * Decimal("100")).quantize(Decimal("0.01")) if weight_sum > 0 else Decimal("0.00")
    )
    raw_grade = grade
    rating_note: str | None = None
    coverage_limited = False
    if total is not None:
        for letter, (threshold, _) in sorted(grade_map.items(), key=lambda kv: -kv[1][0]):
            if total >= Decimal(threshold):
                grade = letter
                break
        raw_grade = grade
        # 覆盖权重不足 50%（如仅利润 1 个维度）时不给 A/B 级：等级封顶 C（谨慎），避免"仅 1/5 维度却强烈推荐"
        if coverage_weight_pct < Decimal("50"):
            coverage_limited = True
            if grade in ("A", "B"):
                grade = "C"
                rating_note = (
                    f"仅覆盖 {len(known)}/{len(WEIGHTS)} 维度（权重覆盖 {coverage_weight_pct}%，低于 50%），"
                    f"等级由 {raw_grade} 封顶为 C（谨慎）；结论仅供参考，需补齐数据后复评"
                )
            else:
                rating_note = (
                    f"仅覆盖 {len(known)}/{len(WEIGHTS)} 维度（权重覆盖 {coverage_weight_pct}%，低于 50%），"
                    "结论仅供参考，需补齐数据后复评"
                )
        action = {"A": "go", "B": "go", "C": "caution", "D": "abandon"}[grade]
    data = {
        "total_score": str(total) if total is not None else None,
        "grade": grade,
        "raw_grade": raw_grade,
        "action": action,
        "action_label": action_labels[action],
        "weights": {k: str(v) for k, v in WEIGHTS.items()},
        "dimension_scores": {k: str(known[k]) if k in known else None for k in WEIGHTS},
        "covered_dimensions": len(known),
        "total_dimensions": len(WEIGHTS),
        "coverage_weight_pct": str(coverage_weight_pct),
        "coverage_limited": coverage_limited,
        "rating_note": rating_note,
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
                 f"总分 {total}（{data['coverage_note']}）→ {grade} / {action_labels[action]}"
                 + (f"；{rating_note}" if rating_note else ""), confidence),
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


def explain_dimension_scores(
    dimensions: Mapping[str, Decimal | str | int | None],
    *,
    market: StageResult,
    trend: StageResult,
    competitor: StageResult,
    profit: StageResult,
    supplier: StageResult | None = None,
    unit_cost_usd: Decimal | str | None = None,
    fx_cny_per_usd: Decimal | str = "7.1",
) -> dict[str, str | None]:
    """为五维得分生成确定性理由（用于 FR-012/FR-013 与页面「各项得分理由」）。"""
    def _score_text(key: str) -> str:
        value = dimensions.get(key)
        return "未评分" if value is None else f"{value} 分"

    reasons: dict[str, str | None] = {key: None for key in WEIGHTS}

    # 市场需求
    if market.status == "ok":
        m = market.data.get("review_stats") or {}
        median = m.get("median")
        if median is not None:
            reasons["demand"] = (
                f"评论数中位数 {median}（市场样本 {market.data.get('sample_size', 0)} 条）；"
                f"评分规则：≥1000→85 / ≥300→70 / ≥50→55 / 其余 40 → {_score_text('demand')}"
            )
        else:
            reasons["demand"] = "市场样本缺评论数，需求维度未评分（不按 0 分计）"
    else:
        reasons["demand"] = f"市场概览未取得可用数据（{market.missing_reason or '显式降级'}），需求维度未评分"

    # 趋势
    if trend.status == "ok":
        reasons["trend"] = (
            f"Google Trends 方向 {trend.data.get('direction')}，前后半段变化 {trend.data.get('growth')}%；"
            f"评分规则：up→85 / stable→60 / down→25 → {_score_text('trend')}"
        )
    else:
        reasons["trend"] = f"趋势数据不可获取（{trend.missing_reason or '显式降级'}），趋势维度未评分"

    # 竞争
    conc_raw = market.data.get("brand_concentration") if market.status == "ok" else None
    if competitor.status == "ok" and competitor.data.get("price_range") and conc_raw:
        conc = to_decimal(conc_raw)
        reasons["competition"] = (
            f"Top3 品牌集中度 {conc}%（<35%→80 / <60%→65 / 其余 45），"
            f"竞品价格区间 {competitor.data.get('price_range')} → {_score_text('competition')}"
        )
    else:
        reasons["competition"] = "缺品牌集中度或竞品价格区间，竞争维度未评分（不按 0 分计）"

    # 盈利能力
    if profit.status in ("ok", "aborted") and profit.data.get("margin_pct") is not None:
        reasons["profit"] = (
            f"利润率 {profit.data.get('margin_pct')}%（目标 {profit.data.get('target_margin_pct')}%）；"
            f"评分规则：≥30%→90 / ≥25%→80 / ≥15%→60 / ≥0→35 / 其余 10 → {_score_text('profit')}"
        )
    else:
        reasons["profit"] = "利润测算未取得利润率，盈利维度未评分"

    # 供应链
    if supplier is None or supplier.status != "ok":
        reasons["supply"] = "1688 无可用报价（供应商寻源未完成），供应链维度未评分"
    else:
        rows = supplier.data.get("suppliers") or []
        if not rows:
            reasons["supply"] = "1688 报价在筛选后为空，供应链维度按最低档 20 分处理"
        else:
            moqs = [Decimal(str(r["min_order_qty"])) for r in rows if r.get("min_order_qty") is not None]
            prices = [to_decimal(r["price"]) for r in rows if r.get("price") not in (None, "")]
            median_moq = statistics.median([float(m) for m in moqs]) if moqs else None
            median_price = statistics.median([float(p) for p in prices]) if prices else None
            planned_cny = (
                float(to_decimal(unit_cost_usd) * to_decimal(fx_cny_per_usd))
                if unit_cost_usd not in (None, "") else None
            )
            reasons["supply"] = (
                f"1688 候选 {len(rows)} 家；中位起订量 "
                f"{int(median_moq) if median_moq is not None else '未知'}；中位报价 "
                f"{median_price if median_price is not None else '未知'} CNY"
                + (f" vs 计划成本 {planned_cny:.2f} CNY" if planned_cny is not None else "")
                + f" → {_score_text('supply')}"
            )
    return reasons


def build_score_stage(
    dimensions: Mapping[str, Decimal | str | int | None],
    *,
    market: StageResult,
    trend: StageResult,
    competitor: StageResult,
    profit: StageResult,
    supplier: StageResult | None = None,
    unit_cost_usd: Decimal | str | None = None,
    fx_cny_per_usd: Decimal | str = "7.1",
    grades: Mapping[str, tuple[int, str]] | None = None,
) -> StageResult:
    """FR-012 综合评分：加权总分 + 等级 + 推荐动作 + 各维度得分理由（缺维度不按 0 分计）。"""
    base = score_product(dimensions, grades=grades)
    reasons = explain_dimension_scores(
        dimensions, market=market, trend=trend, competitor=competitor, profit=profit,
        supplier=supplier, unit_cost_usd=unit_cost_usd, fx_cny_per_usd=fx_cny_per_usd,
    )
    total = base.data.get("total_score")
    decision = (
        f"综合总分 {total}（{base.data.get('grade')} 级 · {base.data.get('grade_label')}）"
        f"→ {base.data.get('action_label')}；{base.data.get('coverage_note')}"
        + (f"；{base.data.get('rating_note')}" if base.data.get("rating_note") else "")
        if total is not None
        else f"无可用维度，未生成总分；{base.data.get('coverage_note')}"
    )
    data = {**base.data, "dimension_reasons": reasons, "decision_summary": decision}
    ev = base.evidence
    return StageResult(
        "score", base.status, base.confidence, base.source, base.missing_reason, data,
        Evidence(ev.source, f"{ev.evidence}；各维度得分理由已列示", ev.confidence, ev.updated_at),
        cached=base.cached,
    )


def _unknown(value: Any) -> str:
    return "未知" if value is None else str(value)


def _count_text(value: Any) -> str:
    """计数类数值展示：整数去掉小数尾巴（852.0 → 852）。"""
    if value is None:
        return "未知"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def build_research_report(
    *,
    keyword: str,
    marketplace: str,
    stages: Sequence[StageResult],
    aborted_reason: str | None = None,
) -> str:
    """FR-013：Markdown 调研报告（结构完整 + 每阶段来源/证据/置信度/更新时间 + 下一步行动）。"""
    stages_by = {s.stage: s for s in stages}

    def not_available(stage: StageResult | None) -> str | None:
        if stage is None:
            return "- 未执行（流程未到达该阶段）"
        if stage.status == "skipped":
            return f"- 未执行：{stage.missing_reason or '前序阶段触发提前终止，本阶段跳过'}"
        if stage.degraded:
            return f"- 未取得可用数据（显式降级）：{stage.missing_reason or '数据源不可用'}"
        return None

    degraded = [s for s in stages if s.degraded]
    executed = [s for s in stages if s.status in ("ok", "degraded", "aborted")]
    score = stages_by.get("score")
    lines = [
        f"# 选品调研报告：{keyword}（{marketplace}）",
        "",
        f"生成时间：{_now()}",
        "",
        "## 执行摘要",
        "",
        f"- 关键词：{keyword}；目标站点：{marketplace}；阶段执行：{len(executed)}/{len(STAGES)}；"
        f"显式降级：{len(degraded)}；提前终止：{'是（' + aborted_reason + '）' if aborted_reason else '否'}",
    ]
    if score is not None and score.status == "ok" and score.data.get("total_score") is not None:
        sd = score.data
        lines.append(
            f"- 综合评分：{sd.get('total_score')} 分（{sd.get('grade')} 级 · {sd.get('grade_label')}）"
            f"→ {sd.get('action_label') or sd.get('action')}；{sd.get('coverage_note')}"
        )
        if sd.get("rating_note"):
            lines.append(f"- 评分限制：{sd.get('rating_note')}")
    elif aborted_reason:
        lines.append(f"- 流程提前终止，未生成综合评分：{aborted_reason}")
    else:
        lines.append("- 综合评分：未生成（前序数据不足）")
    lines.append("- 用途边界：结果用于候选品筛选，不能替代真实销量、供应商资质、物流税费与合规核验。")
    lines.append("")

    # ---- 市场概览
    lines += ["## 市场概览", ""]
    stage = stages_by.get("market_overview")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        ps, rs, cs = d.get("price_stats") or {}, d.get("rating_stats") or {}, d.get("review_stats") or {}
        top_brands = ", ".join(f"{b.get('brand')}（{b.get('count')}）" for b in (d.get("top_brands") or [])[:5]) or "未知"
        lines += [
            f"- 样本规模：{d.get('sample_size', 0)} 条；Amazon 搜索结果总数（约）：{_unknown(d.get('total_results'))}",
            f"- 价格（USD）：均值 {_unknown(ps.get('mean'))} / 中位数 {_unknown(ps.get('median'))} / "
            f"区间 {_unknown(ps.get('min'))}~{_unknown(ps.get('max'))} / 标准差 {_unknown(ps.get('std'))}",
            f"- 评分：均值 {_unknown(rs.get('mean'))}（{rs.get('count', 0)} 条）；"
            f"评论数：中位数 {_unknown(cs.get('median'))}（{cs.get('count', 0)} 条）",
            f"- 品牌格局：品牌数 {_unknown(d.get('brand_count'))}；Top3 集中度 "
            f"{str(d.get('brand_concentration')) + '%' if d.get('brand_concentration') is not None else '未知'}；"
            f"Top 品牌：{top_brands}",
            f"- 新品：{_unknown(d.get('new_product_count'))} 个，占比 {_unknown(d.get('new_product_ratio'))}%"
            f"（{d.get('new_product_basis') or '启发式'}）",
            f"- 口径说明：{d.get('total_results_basis') or '搜索结果为有限样本，不等于完整市场容量'}；{d.get('brand_note') or ''}",
        ]
    lines.append("")

    # ---- 趋势分析
    lines += ["## 趋势分析", ""]
    stage = stages_by.get("trend")
    gate = not_available(stage)
    d = stage.data if stage is not None else {}
    own = d.get("own_store_trend") if isinstance(d, dict) else None
    if gate:
        lines.append(gate)
    else:
        peaks = ", ".join(str(p.get("label")) for p in (d.get("peak_months") or [])) or "无"
        lines += [
            f"- 趋势方向：{_unknown(d.get('direction'))}；前后半段均值变化：{_unknown(d.get('growth'))}%；"
            f"同比增速：{_unknown(d.get('yoy_growth'))}%",
            f"- 峰值月份：{peaks}",
            f"- 计算依据：{d.get('formula') or d.get('note') or '前后半段均值对比（>1.1 上升 / <0.9 下降）'}",
            "- 解读边界：Google Trends 为相对热度指数，不等同于销售额；数据不可获取时的 stable 表示证据不足。",
        ]
    if own:
        own_peaks = ", ".join(str(p.get("label")) for p in (own.get("peak_months") or [])) or "无"
        matched = own.get("skus_queried") or own.get("matched_skus") or []
        lines += [
            "",
            "### ERP 自家经营口径趋势（补充证据，不参与五维评分）",
            f"- 口径：{own.get('source') or 'ERP 自家销量'}；参与聚合 SKU {len(matched)} 个"
            + (f"（{'、'.join(str(s) for s in matched[:5])}）" if matched else "")
            + f"；窗口 {'~'.join(str(w) for w in (own.get('window') or [])) or '—'}",
            f"- 自家销量方向：{_unknown(own.get('direction'))}；前后半段均值变化：{_unknown(own.get('growth'))}%；"
            f"峰值月份：{own_peaks}",
            f"- 计算依据：{own.get('formula') or '—'}",
            "- 解读边界：反映本店铺在售同类 SKU 的实际销量走势，属自家经营口径，"
            "**不等同全市场需求趋势**，不参与五维加权评分，也不触发趋势下行提前终止。",
        ]
        if own.get("truncated"):
            lines.append("- 截断说明：ERP 订单扫描达到页数上限，序列为部分数据。")
    lines.append("")

    # ---- 类目穿透
    lines += ["## 类目穿透", ""]
    stage = stages_by.get("category")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        lines += [
            f"- 类目路径：{' › '.join(d.get('path') or []) or '未知'}（节点数 {d.get('node_count', 0)}）",
            f"- BSR 基准：{_unknown(d.get('bsr_baseline'))}；类目规模估计（搜索结果总数代理）：{_unknown(d.get('category_size_estimate'))}",
            f"- 说明：{d.get('note') or ''}；{d.get('size_basis') or ''}",
        ]
    lines.append("")

    # ---- 竞品分析
    lines += ["## 竞品分析", ""]
    stage = stages_by.get("competitor")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        lines += [
            f"- 竞品数量：{d.get('competitor_count', 0)}；价格区间：{_unknown(d.get('price_range'))}；"
            f"平均评分：{_unknown(d.get('avg_rating'))}；详情覆盖：{_unknown(d.get('detail_coverage'))}",
            f"- 页面完整度均值：{_unknown(d.get('listing_quality_avg'))}（{d.get('listing_quality_basis') or '仅统计已抽样详情行'}）",
        ]
        for row in (d.get("competitors") or [])[:5]:
            bsr = row.get("bsr_primary")
            bsr_text = f"#{bsr.get('rank')} {bsr.get('category')}" if isinstance(bsr, dict) else "未知"
            lines.append(
                f"- {row.get('asin') or '未知 ASIN'}｜{_unknown(row.get('brand'))}｜${_unknown(row.get('price'))}｜"
                f"{_unknown(row.get('rating'))}★｜{_unknown(row.get('review_count'))} 评论｜BSR {bsr_text}｜"
                f"预估月销 {_unknown(row.get('estimated_monthly_sales'))}｜完整度 {_unknown(row.get('listing_quality_score'))}"
            )
        lines.append("- 解读边界：预估月销按 BSR 启发式估算（15000/√BSR），非真实销量；未抽样详情行不计算页面完整度。")
    # 自家经营口径 Top 竞品：即使公开站竞品阶段降级也要展示（这是 ERP 真实经营数据）
    own = (stage.data.get("own_store_competitors") if stage else None)
    if own and (own.get("competitors") or []):
        lines += [
            "",
            "### ERP 自家经营口径 Top 竞品（补充证据，不参与竞争维度评分）",
            f"- 口径：{own.get('source') or 'ERP 自家销量/利润'}；"
            f"关键词匹配 SKU {len(own.get('matched_skus') or [])} 个，"
            f"参与聚合 {len(own.get('skus_queried') or [])} 个，进入排名 {own.get('count', 0)} 个",
            "",
            "| 排名 | SKU | 商品 | 类目 | 订单数 | 贡献利润 | 利润占比 | 订单占比 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for row in (own.get("competitors") or [])[:8]:
            profit = row.get("profit")
            profit_text = (
                f"{profit:.2f} {row.get('currency')}" if isinstance(profit, (int, float)) else "—"
            )
            lines.append(
                f"| {row.get('rank')} | {row.get('sku') or '—'} | {row.get('name') or '—'} | "
                f"{row.get('category') or '—'} | {_count_text(row.get('orders'))} | {profit_text} | "
                f"{_unknown(row.get('profit_share_pct'))}% | {_unknown(row.get('orders_share_pct'))}% |"
            )
        lines += [
            "- 解读边界：这是**本店铺在售同类 SKU** 的实际销量与贡献利润排名（自家经营口径），"
            "**不等同全市场竞争格局**（不代表其他卖家），不参与竞争维度加权评分；"
            "贡献利润未扣广告、头程、税费与管理费用，占比按同币种内计算。",
        ]
        if own.get("budget_exhausted"):
            lines.append("- 截断说明：已达 ERP 查询耗时预算，排名仅含预算内取到的 SKU。")
    lines.append("")

    # ---- 评论洞察
    lines += ["## 评论洞察", ""]
    stage = stages_by.get("review")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        sentiment = d.get("sentiment")
        sentiment_text = (
            f"正面 {sentiment.get('positive')}% / 中性 {sentiment.get('neutral')}% / 负面 {sentiment.get('negative')}%"
            if sentiment else "未知"
        )
        lines += [
            f"- 平均评分：{_unknown(d.get('avg_rating'))}；星级分布：{d.get('rating_distribution') or '未知'}"
            f"（{d.get('rating_distribution_basis') or ''}）",
            f"- 情感比例：{sentiment_text}（{d.get('sentiment_basis') or '星级代理口径'}）",
            f"- 文本来源：{d.get('text_analysis_basis') or d.get('review_source') or '未知'}；"
            f"实际抓取逐条评论：{d.get('collected_review_count', 0)} 条；"
            f"逐条评论状态：{d.get('review_text_status') or 'unknown'}"
            + (f"（{d.get('review_fetch_note')}）" if d.get("review_fetch_note") else ""),
        ]
        if d.get("text_analysis_status") in ("degraded", "partial"):
            lines.append(f"- 文本洞察限制：{d.get('text_analysis_missing_reason') or '文本洞察未完整生成'}（缺评论文本时仅保留评分概况）")
        if d.get("pros"):
            lines.append("- 用户称赞点：" + "；".join(f"{p.get('label')}（提及 {p.get('mentions')}）" for p in d["pros"][:6]))
        if d.get("pains"):
            lines.append("- 用户抱怨点：" + "；".join(f"{p.get('label')}（提及 {p.get('mentions')}）" for p in d["pains"][:6]))
        for item in (d.get("improvements") or [])[:6]:
            lines.append(f"- 改进建议：{item}")
    lines.append("")

    # ---- 关键词策略
    lines += ["## 关键词策略", ""]
    stage = stages_by.get("keyword")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        groups = d.get("groups") or {}
        lines += [
            f"- 关键词数量：{d.get('keyword_count', 0)}；核心词 {len(groups.get('core') or [])} / "
            f"长尾词 {len(groups.get('long_tail') or [])} / 低竞争词 {len(groups.get('low_competition') or [])}",
            f"- 来源：{d.get('source_note') or stage.source}"
            + (f"；{d.get('fallback_note')}" if d.get("fallback_note") else ""),
        ]
        rows = d.get("keywords") or []
        if rows:
            lines += ["", "| 关键词 | 词数 | 竞争度（估算） | 建议 CPC（USD，估算） | 长尾 |", "|---|---|---|---|---|"]
            for k in rows[:8]:
                lines.append(
                    f"| {k.get('keyword')} | {k.get('word_count')} | {k.get('competition_level')} | "
                    f"{k.get('suggested_cpc')} | {'是' if k.get('is_long_tail') else '否'} |"
                )
        lines.append(f"- 口径提示：{d.get('estimate_note') or '搜索量与 CPC 为估算'}")
    lines.append("")

    # ---- 利润测算
    lines += ["## 利润测算", ""]
    stage = stages_by.get("profit")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        a = d.get("assumptions") or {}
        verdict = "低于目标 → 建议调整定价或放弃并提前终止" if d.get("below_target") else "达到目标利润率"
        lines += [
            f"- 售价 ${a.get('price_usd')}；采购成本 ${a.get('unit_cost_usd')}；FBA 尺寸档位 {a.get('size_tier')}",
            f"- 费用：佣金 ${d.get('commission_usd')} + FBA 配送 ${d.get('fba_fulfillment_usd')} + "
            f"仓储 ${d.get('storage_usd')} + 头程 ${d.get('freight_usd')} + 关税 ${d.get('tariff_usd')} "
            f"= 总费用 ${d.get('total_fee_usd')}",
            f"- 净利润 ${d.get('net_profit_usd')}；利润率 {d.get('margin_pct')}%（目标 {d.get('target_margin_pct')}%）→ {verdict}",
            f"- 规则来源：{d.get('fee_rule_source') or '内置可配置费用规则表'}",
        ]
    lines.append("")

    # ---- 供应商信息
    lines += ["## 供应商信息", ""]
    stage = stages_by.get("supplier")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        lines += [
            f"- 已接入平台：{', '.join(d.get('platforms') or ['1688'])}；"
            "Alibaba 平台本期未接入（FR-011 部分满足，不编造其数据）",
            f"- 候选供应商：{d.get('supplier_count', 0)} 家（解析 {d.get('total_fetched', 0)} 条，筛选剔除 {d.get('filtered_out', 0)} 条）；"
            f"报价区间 {_unknown(d.get('price_range'))} CNY；中位价 {_unknown(d.get('median_price'))} CNY；"
            f"中位起订量 {_unknown(d.get('median_moq'))}",
            f"- 字段缺口：{d.get('field_gaps') or ''}",
        ]
        for row in (d.get("suppliers") or [])[:5]:
            lines.append(
                f"- {_unknown(row.get('name'))}｜¥{_unknown(row.get('price'))}｜起订量 {_unknown(row.get('min_order_qty'))}｜"
                f"回头率 {_unknown(row.get('repurchase_rate_pct'))}%｜{row.get('product_title') or ''}"
            )
        erp_quotes = d.get("erp_quotes") or []
        if erp_quotes:
            lines.append(
                f"- ERP 已登记报价（supplier-quotes）：{len(erp_quotes)} 条（含税单价/币种/起订量/起订金额/交期/有效期/版本；"
                "保留原币种，不替代 1688 询价与资质审核）"
            )
            status_counts = d.get("erp_quote_status_counts") or {}
            if status_counts:
                lines.append(
                    "- ERP 报价状态："
                    + "、".join(f"{k} {v} 条" for k, v in sorted(status_counts.items()))
                    + f"（有效 effective {d.get('erp_quote_effective_count', 0)} 条；过期/停用报价仅作历史参考）"
                )
            for q in erp_quotes[:5]:
                lines.append(
                    f"  - {_unknown(q.get('quote_no'))}｜{_unknown(q.get('supplier_name'))}｜SKU {_unknown(q.get('sku'))}｜"
                    f"{_unknown(q.get('currency'))} {_unknown(q.get('unit_price'))}｜起订量 {_unknown(q.get('minimum_quantity'))}｜"
                    f"交期 {_unknown(q.get('lead_days'))} 天｜有效期 {_unknown(q.get('valid_from'))}~{_unknown(q.get('valid_to'))}｜"
                    f"状态 {_unknown(q.get('status'))} v{_unknown(q.get('version'))}"
                )
        elif d.get("erp_quote_note") or d.get("erp_quote_error"):
            lines.append(f"- ERP 报价：{d.get('erp_quote_note') or d.get('erp_quote_error')}")
        if d.get("erp_filter_note"):
            lines.append(f"- {d['erp_filter_note']}")
        if d.get("currency_note"):
            lines.append(f"- {d['currency_note']}")
        if d.get("filter_note"):
            lines.append(f"- 筛选：{d['filter_note']}")
        lines.append(f"- 解读边界：{d.get('note') or '候选清单只是询价线索，不代表资质审核通过'}")
    lines.append("")

    # ---- 综合评分与建议
    lines += ["## 综合评分与建议", ""]
    stage = stages_by.get("score")
    gate = not_available(stage)
    if gate:
        lines.append(gate)
    else:
        d = stage.data
        lines += [
            f"- 总分：{_unknown(d.get('total_score'))}；等级：{d.get('grade')}（{d.get('grade_label')}）；"
            f"推荐动作：{d.get('action')}（{d.get('action_label') or d.get('action')}）",
            f"- 覆盖度：{d.get('covered_dimensions')}/{d.get('total_dimensions')}"
            f"（权重覆盖 {d.get('coverage_weight_pct')}%）；{d.get('coverage_note')}",
            f"- 结论：{d.get('decision_summary') or d.get('coverage_note')}",
            *([f"- 评分限制：{d.get('rating_note')}"] if d.get("rating_note") else []),
            "",
            "| 维度 | 权重 | 得分 | 评分理由 |",
            "|---|---|---|---|",
        ]
        reasons = d.get("dimension_reasons") or {}
        for key, weight in (d.get("weights") or {}).items():
            lines.append(
                f"| {DIMENSION_LABELS.get(key, key)} | {weight} | {_unknown((d.get('dimension_scores') or {}).get(key))} | "
                f"{reasons.get(key) or '—'} |"
            )
        lines.append("- 权重：市场需求 30% / 趋势 15% / 竞争 25% / 利润 20% / 供应链 10%；缺失维度排除分母，不按 0 分计。")
    lines.append("")

    # ---- 结论与证据表（每阶段来源 / 证据 / 置信度 / 数据更新时间）
    lines += [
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
    keyword_stage = stages_by.get("keyword")
    if keyword_stage and keyword_stage.status == "ok" and keyword_stage.data.get("fallback_used"):
        partial.append("关键词研究（当前为预设扩展词兜底，非实时搜索建议，置信度 Low）")
    if missing or partial:
        lines += ["", "## 待补数据清单", ""]
        lines += [f"- {name}：未取得可用数据，已显式降级，不参与评分" for name in missing]
        lines += [f"- {name}" for name in partial]

    # ---- 下一步行动建议（确定性规则，不构成收益承诺）
    lines += ["", "## 下一步行动建议", ""]
    actions: list[str] = [
        "人工复核目标站点的真实需求、竞争格局、完整成本（尺寸重量/物流/税费/退货/促销）与合规、知识产权要求；综合评分只作筛选起点。"
    ]
    review_stage = stages_by.get("review")
    if review_stage is not None and review_stage.status == "ok":
        rd = review_stage.data
        top_pains = [p.get("label") for p in (rd.get("pains") or [])[:3] if p.get("label")]
        if top_pains:
            actions.append(
                "把高频痛点转成打样验收项：" + "、".join(top_pains) + "；向供应商索取样品并逐项验收后再决定首批采购。"
            )
        if rd.get("review_text_status") != "ok":
            actions.append(
                "逐条公开评论未取得（登录/风控拦截或未配置抓取源）：当前文本洞察基于 Amazon「Customers say」摘要，"
                "建议登录 Seller Central 核实真实差评与退货原因后再定型。"
            )
    supplier_stage = stages_by.get("supplier")
    if supplier_stage is not None and supplier_stage.status == "ok" and (supplier_stage.data.get("suppliers") or []):
        sd = supplier_stage.data
        actions.append(
            "对 1688 候选供应商逐一询价、索样并核验资质/交期/知识产权；Alibaba 平台本期未接入，可在 1688 之外人工补充询价。"
        )
        try:
            moq = sd.get("median_moq")
            price = sd.get("median_price")
            if moq is not None and price is not None:
                capital = (Decimal(str(moq)) * to_decimal(price)).quantize(Decimal("0.01"))
                actions.append(
                    f"首批资金占用估算：中位起订量 {moq} 件 × 中位价 ¥{price} ≈ ¥{capital}（不含物流与推广费用），"
                    "若试单量低于起订量需先谈小批量试单。"
                )
        except (TypeError, ValueError):
            pass
    if profit and profit.data:
        if profit.data.get("below_target"):
            actions.append(
                f"当前利润率 {profit.data.get('margin_pct')}% 低于目标 {profit.data.get('target_margin_pct')}%："
                "先调整定价或成本假设并重新测算，未达标前不建议推进。"
            )
        else:
            actions.append(
                "用供应商有效报价与准确尺寸重量重算利润（当前售价/成本为假设值，费率为内置规则表），确认利润率仍达标。"
            )
    if keyword_stage and keyword_stage.status == "ok":
        if keyword_stage.data.get("fallback_used"):
            actions.append(
                "关键词当前为预设扩展词兜底（非实时）：投放前用 Amazon 广告后台或关键词工具复核搜索量与 CPC。"
            )
        else:
            actions.append("关键词搜索量与建议 CPC 为估算：投放前用广告平台数据复核后再用于标题与广告预算。")
    trend_stage = stages_by.get("trend")
    if trend_stage is not None and trend_stage.status == "ok":
        peaks = trend_stage.data.get("peak_months") or []
        if peaks:
            actions.append(
                f"结合趋势峰值月份（{', '.join(str(p.get('label')) for p in peaks[:3])}）安排试销与备货节奏，避免旺季前断货或淡季压货。"
            )
    if degraded:
        actions.append("按「待补数据清单」补齐降级阶段数据后复跑调研；缺失维度不按 0 分计。")
    lines += [f"{idx}. {text}" for idx, text in enumerate(actions, 1)]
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
        if d.get("collected_review_count"):
            return (
                f"实际评论 {d.get('collected_review_count')} 条；评分均值 {d.get('avg_rating')}；"
                f"好评点 {len(d.get('pros') or [])} / 痛点 {len(d.get('pains') or [])}"
            )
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
                + ("预设扩展词兜底（非实时）" if d.get("fallback_used") else "搜索量与 CPC 为估算"))
    if result.stage == "profit":
        return f"净利润 ${d.get('net_profit_usd')}；利润率 {d.get('margin_pct')}%"
    if result.stage == "supplier":
        erp_n = d.get("erp_quote_count") or 0
        return (
            f"1688 候选 {d.get('supplier_count', 0)} 家；报价区间 {d.get('price_range')}（CNY，按价格升序）；"
            + (f"ERP 已登记报价 {erp_n} 条；" if erp_n else "")
            + "Alibaba 未接入"
        )
    if result.stage == "score":
        return f"总分 {d.get('total_score')}（{d.get('grade')}/{d.get('action_label') or d.get('action')}）；{d.get('coverage_note')}"
    return f"状态 {result.status}"
