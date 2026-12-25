"""选品调研 Agent 九步 Pipeline 编排（FR-003 ~ FR-013、FR-015、FR-016）。

顺序固定：市场概览 → 趋势分析 → 类目穿透 → 竞品分析 → 评论分析 → 关键词研究 →
利润测算 → 供应商寻源 → 综合评分。
- 数据源：Amazon 搜索页 + 商品详情页 + 搜索建议、Google Trends、1688 频道页、
  内置可配置费用规则表；
- 商品详情抽样抓取一次，复用至市场品牌、竞品详情、评论星级分布与摘要、类目面包屑；
- 趋势下行、利润率低于目标线 → 提前终止，后续阶段标 skipped；
- 数据源失败/无数据 → 显式降级（空结构 + Low + 缺失原因），不使用预设词替代真实数据；
- 按「工具名 + 参数」缓存 6 小时，命中标记 cached=True；失败不缓存；写侧不涉及；
- run_tool() 支持单工具执行并共用同一缓存键；run(on_event=...) 推送各阶段 running/完成状态；
- 报告生成失败时降级为各模块 JSON 摘要（FR-013）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Mapping, Protocol, Sequence
from uuid import uuid4

from src.agents.run_index import research_run_record
from src.repositories.snapshot import TTLCache
from src.rules.product_research import (
    STAGES,
    STAGE_LABELS,
    StageResult,
    analyze_competitors,
    analyze_keywords,
    analyze_market,
    analyze_reviews,
    analyze_suppliers,
    analyze_trend,
    build_category_tree,
    build_research_report,
    compute_profit,
    degraded_stage,
    derive_dimension_scores,
    score_product,
    should_abort_on_profit,
    should_abort_on_trend,
)


class AmazonSearchPort(Protocol):
    last_error: str
    last_status: int | None
    request_attempts: int

    def search(self, keyword: str, marketplace: str = "US", limit: int = 10) -> list[dict[str, Any]]: ...


class AmazonProductPort(Protocol):
    last_error: str

    def fetch(self, asin: str, marketplace: str = "US") -> dict[str, Any] | None: ...


class AmazonAutocompletePort(Protocol):
    last_error: str

    def suggest(self, keyword: str, marketplace: str = "US", max_keywords: int = 20) -> list[str]: ...


class Supplier1688Port(Protocol):
    last_error: str

    def search(self, keyword: str, max_results: int = 20) -> list[dict[str, Any]]: ...


class GoogleTrendsPort(Protocol):
    last_error: Exception | None

    def fetch(self, keyword: str, marketplace: str = "US", timeframe: str = "12m") -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class ResearchRequest:
    keyword: str
    marketplace: str = "US"
    timeframe: str = "12m"
    price_usd: Decimal | str = "29.99"
    unit_cost_usd: Decimal | str = "8.50"
    target_margin_pct: Decimal | str = "25"
    size_tier: str = "small_standard"
    limit: int = 20
    refresh_cache: bool = False
    detail_limit: int = 3
    max_keywords: int = 20
    supplier_max_results: int = 20
    supplier_max_price_cny: Decimal | str | None = None
    supplier_max_moq: int | None = None
    fx_cny_per_usd: Decimal | str = "7.1"

    def __post_init__(self) -> None:
        if not (self.keyword or "").strip():
            raise ValueError("关键词不能为空")
        if self.limit <= 0:
            raise ValueError("limit 必须为正")
        if self.detail_limit < 0:
            raise ValueError("detail_limit 不能为负")
        if self.max_keywords <= 0:
            raise ValueError("max_keywords 必须为正")
        if self.supplier_max_results <= 0:
            raise ValueError("supplier_max_results 必须为正")
        if self.supplier_max_moq is not None and self.supplier_max_moq < 0:
            raise ValueError("supplier_max_moq 不能为负")


@dataclass(frozen=True)
class ResearchRun:
    run_id: str
    keyword: str
    marketplace: str
    status: str  # COMPLETED | ABORTED
    aborted_reason: str | None
    stages: tuple[StageResult, ...]
    skipped_stages: tuple[str, ...]
    report_markdown: str
    cache_hits: tuple[str, ...] = ()
    created_at: str = ""

    def stage(self, key: str) -> StageResult | None:
        return next((s for s in self.stages if s.stage == key), None)

    @property
    def evidence_table(self) -> list[dict[str, str]]:
        def _label(s: StageResult) -> str:
            if s.degraded:
                return "显式降级"
            if s.status == "ok" and s.data.get("text_analysis_status") == "degraded":
                return "部分接入（文本洞察降级）"
            if s.status == "ok" and s.data.get("text_analysis_status") == "partial":
                return "部分接入（摘要未命中词典）"
            return "已执行" if s.status == "ok" else s.status

        return [
            {"阶段": STAGE_LABELS.get(s.stage, s.stage), **s.evidence.as_dict(), "状态": _label(s)}
            for s in self.stages
        ]


_EMPTY_CATEGORY = {
    "category_tree": [], "node_count": 0, "bsr_baseline": None,
    "category_size_estimate": None,
}
_EMPTY_KEYWORD = {"keywords": [], "keyword_count": 0,
                 "groups": {"core": [], "long_tail": [], "low_competition": []}}
_EMPTY_SUPPLIER = {"suppliers": [], "supplier_count": 0, "price_range": None, "platform": "1688"}


def _skipped(stage: str) -> StageResult:
    from src.rules.product_research import Evidence

    return StageResult(
        stage=stage, status="skipped", confidence="Low", source="提前终止",
        missing_reason="前序阶段触发提前终止，本阶段未执行", data={"status": "skipped"},
        evidence=Evidence("提前终止", "前序阶段触发提前终止，本阶段未执行", "Low"),
    )


def _mark_cached(stage: StageResult) -> StageResult:
    return StageResult(
        stage.stage, stage.status, stage.confidence, stage.source,
        stage.missing_reason, stage.data, stage.evidence, cached=True,
    )


def _stage_state(stage: StageResult) -> str:
    """进度事件状态：ok / degraded / aborted / skipped（与 UI 展示映射一致）。"""
    return stage.status if stage.status in {"ok", "degraded", "aborted", "skipped"} else "ok"


def _fallback_report_markdown(
    request: "ResearchRequest",
    stages: Sequence[StageResult],
    aborted_reason: str | None,
    exc: Exception,
) -> str:
    """FR-013：报告生成失败时降级为各模块 JSON 数据的简单汇总。"""
    payload = {
        "keyword": request.keyword,
        "marketplace": request.marketplace,
        "aborted_reason": aborted_reason,
        "stages": [
            {
                "stage": s.stage,
                "status": s.status,
                "confidence": s.confidence,
                "source": s.source,
                "missing_reason": s.missing_reason,
                "data": s.data,
            }
            for s in stages
        ],
    }
    return "\n".join([
        f"# 选品调研报告：{request.keyword}（{request.marketplace}）",
        "",
        "报告生成失败，已按 FR-013 降级为各模块 JSON 数据汇总（未丢失阶段结果）。",
        f"- 失败原因：{type(exc).__name__}: {exc}",
        f"- 提前终止：{aborted_reason or '否'}",
        "",
        "```json",
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        "```",
    ])


class ProductResearchAgent:
    def __init__(
        self,
        *,
        amazon_source: AmazonSearchPort,
        trends_source: GoogleTrendsPort,
        product_source: AmazonProductPort | None = None,
        autocomplete_source: AmazonAutocompletePort | None = None,
        supplier_source: Supplier1688Port | None = None,
        cache: TTLCache | None = None,
        cache_ttl_seconds: int = 21600,
        run_store: Any | None = None,
    ) -> None:
        self.amazon = amazon_source
        self.trends = trends_source
        self.product = product_source
        self.autocomplete = autocomplete_source
        self.supplier = supplier_source
        self.cache = cache if cache is not None else TTLCache(ttl_seconds=cache_ttl_seconds)
        self.run_store = run_store

    def _record_run_index(self, run: ResearchRun) -> None:
        """写入跨 Agent 运行索引（辅助展示；失败不影响调研结果与报告）。"""
        if self.run_store is None or not hasattr(self.run_store, "save_run_record"):
            return
        try:
            self.run_store.save_run_record(research_run_record(run))
        except Exception:  # noqa: BLE001
            pass

    def _cached(self, key: tuple[Any, ...], fn, *, refresh: bool) -> tuple[Any, bool]:
        if not refresh:
            hit = self.cache.get(key)
            if hit is not None:
                return hit, True
        value = fn()
        if value is not None:
            self.cache.set(key, value)
        return value, False

    def _fetch_products(
        self, request: ResearchRequest
    ) -> tuple[list[dict[str, Any]] | None, int | None, bool]:
        """市场搜索样本（与九步 Pipeline 共用缓存键 market_overview）。"""
        product_key = ("market_overview", request.keyword, request.marketplace, request.limit)

        def _fetch_products_cached() -> tuple[list[dict[str, Any]], int | None] | None:
            try:
                rows = self.amazon.search(request.keyword, request.marketplace, request.limit)
                if not rows:
                    return None
                return rows, getattr(self.amazon, "last_total_results", None)
            except Exception:  # noqa: BLE001 - 交由显式降级
                return None

        cached_products, hit = self._cached(
            product_key, _fetch_products_cached, refresh=request.refresh_cache
        )
        if cached_products:
            rows, total = cached_products
            return list(rows), total, hit
        return None, None, hit

    def _fetch_one_detail(self, asin: str, marketplace: str) -> dict[str, Any] | None:
        if self.product is None:
            return None
        try:
            return self.product.fetch(asin, marketplace) or None
        except Exception:  # noqa: BLE001 - 失败不缓存，交由显式降级/回退
            return None

    def _fetch_details(
        self, products: Sequence[Mapping[str, Any]], request: ResearchRequest
    ) -> tuple[dict[str, dict[str, Any]], int]:
        """抽样抓取商品详情一次（并发最多 3 个），供市场品牌/竞品/评论/类目复用。"""
        details: dict[str, dict[str, Any]] = {}
        cached_hits = 0
        if self.product is None or request.detail_limit <= 0 or not products:
            return details, cached_hits
        asins = [str(p.get("ASIN")) for p in products if p.get("ASIN")][: request.detail_limit]
        pending: dict[str, tuple[Any, ...]] = {}
        for asin in asins:
            key = ("product_detail", asin, request.marketplace)
            if not request.refresh_cache:
                hit = self.cache.get(key)
                if hit:
                    details[asin] = hit
                    cached_hits += 1
                    continue
            pending[asin] = key
        if not pending:
            return details, cached_hits

        fetched: dict[str, dict[str, Any] | None] = {}
        if len(pending) == 1:
            asin = next(iter(pending))
            fetched[asin] = self._fetch_one_detail(asin, request.marketplace)
        else:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=min(3, len(pending))) as pool:
                futures = {
                    pool.submit(self._fetch_one_detail, asin, request.marketplace): asin
                    for asin in pending
                }
                for future, asin in futures.items():
                    fetched[asin] = future.result()
        for asin, key in pending.items():
            detail = fetched.get(asin)
            if detail:
                details[asin] = detail
                self.cache.set(key, detail)
        return details, cached_hits

    def run(
        self,
        request: ResearchRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> ResearchRun:
        stages: list[StageResult] = []
        skipped: list[str] = []
        cache_hits: list[str] = []
        aborted_reason: str | None = None

        def emit(stage_key: str, state: str, detail: str = "") -> None:
            if on_event is None:
                return
            try:
                on_event({"stage": stage_key, "state": state, "detail": detail})
            except Exception:  # noqa: BLE001 - 进度回调失败不得影响调研
                pass

        # 1) 市场概览：Amazon 搜索结果（失败显式降级）
        emit("market_overview", "running")
        products, total_results, products_hit = self._fetch_products(request)
        if products_hit:
            cache_hits.append(STAGE_LABELS["market_overview"])

        details, detail_hits = self._fetch_details(products or [], request)
        details_all_cached = bool(details) and detail_hits == len(details)
        market = analyze_market(products or [], details=details, total_results=total_results)
        if products_hit or details_all_cached:
            market = _mark_cached(market)
        stages.append(market)
        if market.degraded and getattr(self.amazon, "last_error", ""):
            stages[-1] = degraded_stage(
                "market_overview", f"{market.missing_reason}；诊断：{self.amazon.last_error}",
                empty_data=market.data, source=market.source,
            )
        emit("market_overview", _stage_state(stages[-1]), stages[-1].missing_reason or "")

        # 2) 趋势分析：Google Trends（失败 → stable + Low；down → 提前终止）
        emit("trend", "running")
        trend_key = ("trend", request.keyword, request.marketplace, request.timeframe)

        def _fetch_trend() -> dict[str, Any] | None:
            try:
                return self.trends.fetch(request.keyword, request.marketplace, request.timeframe)
            except Exception:  # noqa: BLE001
                return None

        trend_payload, trend_hit = self._cached(trend_key, _fetch_trend, refresh=request.refresh_cache)
        trend = analyze_trend(trend_payload, error=(
            "Google Trends 数据不可获取"
            + (f"；诊断：{self.trends.last_error}" if getattr(self.trends, "last_error", None) else "")
        ))
        if trend_hit:
            trend = _mark_cached(trend)
            cache_hits.append(STAGE_LABELS["trend"])
        stages.append(trend)
        emit("trend", _stage_state(trend), trend.missing_reason or "")
        if should_abort_on_trend(trend):
            aborted_reason = "趋势分析判定为下行（down），建议放弃并提前终止后续调研"
            for stage in STAGES[2:]:
                skipped.append(stage)
                stages.append(_skipped(stage))
                emit(stage, "skipped", "前序阶段触发提前终止，本阶段未执行")
            return self._finalize(request, "ABORTED", aborted_reason, stages, skipped, cache_hits)

        # 3) 类目穿透：商品详情页面包屑 + BSR + 规模代理
        emit("category", "running")
        category_stage = self._run_category(request, details, total_results)
        if products_hit or details_all_cached:
            category_stage = _mark_cached(category_stage)
        stages.append(category_stage)
        emit("category", _stage_state(category_stage), category_stage.missing_reason or "")

        # 4) 竞品分析：搜索卡片 + 抽样商品详情
        emit("competitor", "running")
        competitor = analyze_competitors(products or [], details=details)
        if products_hit or details_all_cached:
            competitor = _mark_cached(competitor)
        stages.append(competitor)
        emit("competitor", _stage_state(competitor), competitor.missing_reason or "")

        # 5) 评论分析：商品详情页星级分布 + Customers say 摘要；无详情时回退卡片统计
        emit("review", "running")
        review = analyze_reviews(products or [], context_asins=competitor.data.get("asins", []),
                                 details=details)
        if products_hit or details_all_cached:
            review = _mark_cached(review)
        stages.append(review)
        emit("review", _stage_state(review), review.missing_reason or "")

        # 6) 关键词研究：Amazon Autocomplete；不可用时显式降级
        emit("keyword", "running")
        keyword_stage = self._run_keyword(request)
        if keyword_stage.cached:
            cache_hits.append(STAGE_LABELS["keyword"])
        stages.append(keyword_stage)
        emit("keyword", _stage_state(keyword_stage), keyword_stage.missing_reason or "")

        # 7) 利润测算：内置可配置规则表（低于目标利润率提前终止）
        emit("profit", "running")
        profit_key = ("profit", request.price_usd, request.unit_cost_usd,
                      request.size_tier, request.target_margin_pct)

        def _calc_profit() -> StageResult:
            return compute_profit(
                {"price_usd": request.price_usd, "unit_cost_usd": request.unit_cost_usd,
                 "size_tier": request.size_tier},
                target_margin_pct=request.target_margin_pct,
            )

        profit_base, profit_hit = self._cached(profit_key, _calc_profit, refresh=request.refresh_cache)
        profit = _mark_cached(profit_base) if profit_hit else profit_base
        if profit_hit:
            cache_hits.append(STAGE_LABELS["profit"])
        stages.append(profit)
        emit("profit", _stage_state(profit), profit.missing_reason or "")
        if should_abort_on_profit(profit):
            aborted_reason = (
                f"利润率 {profit.data.get('margin_pct')}% 低于目标 {request.target_margin_pct}%，"
                "建议调整定价或放弃并提前终止"
            )
            for stage in STAGES[7:]:
                skipped.append(stage)
                stages.append(_skipped(stage))
                emit(stage, "skipped", "前序阶段触发提前终止，本阶段未执行")
            return self._finalize(request, "ABORTED", aborted_reason, stages, skipped, cache_hits)

        # 8) 供应商寻源：1688 频道页报价
        emit("supplier", "running")
        supplier_stage = self._run_supplier(request)
        if supplier_stage.cached:
            cache_hits.append(STAGE_LABELS["supplier"])
        stages.append(supplier_stage)
        emit("supplier", _stage_state(supplier_stage), supplier_stage.missing_reason or "")

        # 9) 综合评分：五维加权，缺失维度排除分母
        emit("score", "running")
        by_key = {s.stage: s for s in stages}
        dimensions = derive_dimension_scores(
            by_key["market_overview"], by_key["trend"], by_key["competitor"], by_key["profit"],
            supplier=by_key["supplier"], unit_cost_usd=request.unit_cost_usd,
            fx_cny_per_usd=request.fx_cny_per_usd,
        )
        score_stage = score_product(dimensions)
        stages.append(score_stage)
        emit("score", _stage_state(score_stage), score_stage.missing_reason or "")
        return self._finalize(request, "COMPLETED", None, stages, skipped, cache_hits)

    def run_tool(self, intent: str, request: ResearchRequest) -> StageResult | None:
        """单工具执行（FR-002 意图路由）：与九步 Pipeline 共用缓存键；无对应工具返回 None。

        - score 需要五维上游结果：执行完整 Pipeline 后返回 score 阶段（复用 6h 缓存）；
        - 数据源失败时返回显式降级阶段，由路由器按「单工具失败 → 通用问答」处理。
        """
        if intent == "trend":
            trend_key = ("trend", request.keyword, request.marketplace, request.timeframe)

            def _fetch_trend() -> dict[str, Any] | None:
                try:
                    return self.trends.fetch(request.keyword, request.marketplace, request.timeframe)
                except Exception:  # noqa: BLE001
                    return None

            payload, hit = self._cached(trend_key, _fetch_trend, refresh=request.refresh_cache)
            stage = analyze_trend(payload, error=(
                "Google Trends 数据不可获取"
                + (f"；诊断：{self.trends.last_error}" if getattr(self.trends, "last_error", None) else "")
            ))
            return _mark_cached(stage) if hit else stage
        if intent == "keyword":
            return self._run_keyword(request)
        if intent == "supplier":
            return self._run_supplier(request)
        if intent == "profit":
            profit_key = ("profit", request.price_usd, request.unit_cost_usd,
                          request.size_tier, request.target_margin_pct)

            def _calc_profit() -> StageResult:
                return compute_profit(
                    {"price_usd": request.price_usd, "unit_cost_usd": request.unit_cost_usd,
                     "size_tier": request.size_tier},
                    target_margin_pct=request.target_margin_pct,
                )

            base, hit = self._cached(profit_key, _calc_profit, refresh=request.refresh_cache)
            return _mark_cached(base) if hit else base
        if intent == "score":
            run = self.run(request)
            return run.stage("score")
        if intent not in {"market_overview", "competitor", "review", "category"}:
            return None

        products, total_results, products_hit = self._fetch_products(request)
        details, detail_hits = self._fetch_details(products or [], request)
        details_all_cached = bool(details) and detail_hits == len(details)
        if intent == "category":
            stage = self._run_category(request, details, total_results)
            if products_hit or details_all_cached:
                stage = _mark_cached(stage)
            return stage
        if intent == "market_overview":
            stage = analyze_market(products or [], details=details, total_results=total_results)
            if products_hit or details_all_cached:
                stage = _mark_cached(stage)
            if stage.degraded and getattr(self.amazon, "last_error", ""):
                stage = degraded_stage(
                    "market_overview", f"{stage.missing_reason}；诊断：{self.amazon.last_error}",
                    empty_data=stage.data, source=stage.source,
                )
            return stage
        if intent == "competitor":
            stage = analyze_competitors(products or [], details=details)
        else:  # review
            context_asins = [str(p.get("ASIN")) for p in (products or []) if p.get("ASIN")]
            stage = analyze_reviews(products or [], context_asins=context_asins, details=details)
        if products_hit or details_all_cached:
            stage = _mark_cached(stage)
        return stage

    def _run_category(
        self, request: ResearchRequest, details: Mapping[str, Mapping[str, Any]], total_results: int | None
    ) -> StageResult:
        if not details:
            reason = (
                "未配置商品详情爬虫，无法获取类目面包屑"
                if self.product is None
                else "抽样商品详情页未返回数据（可能 403/验证码），无法获取类目面包屑"
            )
            return degraded_stage(
                "category", reason, empty_data=_EMPTY_CATEGORY,
                source="Amazon 商品详情页面包屑",
            )
        detail = next((d for d in details.values() if d.get("breadcrumbs")), None)
        if detail is None:
            return degraded_stage(
                "category", "抽样商品详情页未解析到类目面包屑（页面可能无类目导航或结构变化）",
                empty_data=_EMPTY_CATEGORY,
                source="Amazon 商品详情页面包屑",
            )
        return build_category_tree(
            detail, keyword=request.keyword, marketplace=request.marketplace,
            total_results=total_results,
        )

    def _run_keyword(self, request: ResearchRequest) -> StageResult:
        suggestions: list[str] | None = None
        hit = False
        if self.autocomplete is not None:
            key = ("keywords", request.keyword, request.marketplace, request.max_keywords)

            def _fetch_kw() -> list[str] | None:
                try:
                    return self.autocomplete.suggest(request.keyword, request.marketplace, request.max_keywords) or None
                except Exception:  # noqa: BLE001 - 交由显式降级
                    return None

            suggestions, hit = self._cached(key, _fetch_kw, refresh=request.refresh_cache)
        if suggestions:
            stage = analyze_keywords(
                suggestions, request.keyword, max_keywords=request.max_keywords, source="Amazon Autocomplete"
            )
            if hit:
                stage = StageResult(stage.stage, stage.status, stage.confidence, stage.source,
                                    stage.missing_reason, stage.data, stage.evidence, cached=True)
            return stage
        diag = getattr(self.autocomplete, "last_error", "") if self.autocomplete is not None else ""
        reason = (
            "未配置 Amazon 联想词爬虫" if self.autocomplete is None
            else f"未获取到 Amazon 联想词（{diag or '无结果'}）；不使用预设扩展词替代真实数据"
        )
        return degraded_stage("keyword", reason, empty_data=_EMPTY_KEYWORD, source="Amazon Autocomplete")

    def _run_supplier(self, request: ResearchRequest) -> StageResult:
        offers: list[dict[str, Any]] | None = None
        hit = False
        if self.supplier is not None:
            key = ("supplier", request.keyword, request.supplier_max_results)

            def _fetch_sup() -> list[dict[str, Any]] | None:
                try:
                    return self.supplier.search(request.keyword, request.supplier_max_results) or None
                except Exception:  # noqa: BLE001
                    return None

            offers, hit = self._cached(key, _fetch_sup, refresh=request.refresh_cache)
        if offers:
            stage = analyze_suppliers(
                offers, keyword=request.keyword,
                max_price_cny=request.supplier_max_price_cny, max_moq=request.supplier_max_moq,
            )
            if hit:
                stage = StageResult(stage.stage, stage.status, stage.confidence, stage.source,
                                    stage.missing_reason, stage.data, stage.evidence, cached=True)
            return stage
        diag = getattr(self.supplier, "last_error", "") if self.supplier is not None else "未配置 1688 供应商爬虫"
        return degraded_stage(
            "supplier", f"1688 频道页未返回可用报价（{diag or '无结果'}）",
            empty_data=_EMPTY_SUPPLIER, source="1688 频道页",
        )

    def _finalize(
        self,
        request: ResearchRequest, status: str, reason: str | None,
        stages: Sequence[StageResult], skipped: Sequence[str], cache_hits: Sequence[str],
    ) -> ResearchRun:
        from datetime import datetime, timezone

        try:
            report = build_research_report(
                keyword=request.keyword, marketplace=request.marketplace,
                stages=stages, aborted_reason=reason,
            )
        except Exception as exc:  # noqa: BLE001 - FR-013 报告生成失败降级为 JSON 汇总
            report = _fallback_report_markdown(request, stages, reason, exc)
        run = ResearchRun(
            run_id=f"RCH-{uuid4().hex[:12].upper()}",
            keyword=request.keyword,
            marketplace=request.marketplace,
            status=status,
            aborted_reason=reason,
            stages=tuple(stages),
            skipped_stages=tuple(skipped),
            report_markdown=report,
            cache_hits=tuple(cache_hits),
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self._record_run_index(run)
        return run


def build_default_agent(
    *, cache_ttl_seconds: int = 21600, run_store: Any | None = None
) -> ProductResearchAgent:
    from src.adapters.amazon_autocomplete import AmazonAutocompleteCrawler
    from src.adapters.amazon_crawler import AmazonSearchCrawler
    from src.adapters.amazon_product import AmazonProductCrawler
    from src.adapters.google_trends import GoogleTrendsProvider
    from src.adapters.supplier_1688 import Alibaba1688Crawler

    return ProductResearchAgent(
        amazon_source=AmazonSearchCrawler(),
        trends_source=GoogleTrendsProvider(),
        product_source=AmazonProductCrawler(),
        autocomplete_source=AmazonAutocompleteCrawler(),
        supplier_source=Alibaba1688Crawler(),
        cache=TTLCache(ttl_seconds=cache_ttl_seconds),
        run_store=run_store,
    )


def suggest_reference_params(
    agent: ProductResearchAgent,
    keyword: str,
    marketplace: str = "US",
    *,
    search_limit: int = 20,
    supplier_max_results: int = 20,
    fx_cny_per_usd: Decimal | str = "7.1",
) -> dict[str, Any]:
    """按品类实时采集参考售价与成本，供页面回填利润测算输入。

    - 参考售价 = Amazon 搜索结果价格中位数（USD）；
    - 参考成本 = 1688 频道页报价中位数（CNY）÷ 汇率（默认 7.1），不含头程/关税
      （利润规则表中头程与关税另行计费，避免重复）；
    - 任一数据源失败或无样本时返回 None 并附 warnings，不臆造数值。
    """
    import statistics

    from src.domain.money import quantize_cent, to_decimal
    from src.rules.product_research import parse_price

    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("关键词不能为空")
    fx = to_decimal(fx_cny_per_usd)
    if fx <= 0:
        raise ValueError("汇率必须为正")

    result: dict[str, Any] = {
        "keyword": keyword,
        "marketplace": marketplace,
        "fx_cny_per_usd": str(fx),
        "price_usd": None,
        "price_basis": None,
        "unit_cost_usd": None,
        "cost_basis": None,
        "warnings": [],
    }

    products: list[dict[str, Any]] = []
    try:
        def _fetch_products() -> tuple[list[dict[str, Any]], int | None] | None:
            rows = list(agent.amazon.search(keyword, marketplace, search_limit) or [])
            if not rows:
                return None
            return rows, getattr(agent.amazon, "last_total_results", None)

        # 与九步 Pipeline 共用缓存键，避免参考参数与正式调研重复抓取
        cached_products, _ = agent._cached(
            ("market_overview", keyword, marketplace, search_limit), _fetch_products, refresh=False
        )
        if cached_products:
            products = list(cached_products[0])
    except Exception as exc:  # noqa: BLE001 - 页面显式提示，不让异常中断表单
        result["warnings"].append(f"Amazon 搜索失败：{type(exc).__name__}: {exc}")
    prices = [p for p in (parse_price(x.get("价格")) for x in products) if p is not None]
    if prices:
        median = quantize_cent(Decimal(str(statistics.median([float(p) for p in prices]))))
        result["price_usd"] = str(median)
        result["price_basis"] = {
            "source": "Amazon 搜索结果价格",
            "sample_size": len(prices),
            "median_usd": str(median),
            "min_usd": str(min(prices)),
            "max_usd": str(max(prices)),
        }
    elif not result["warnings"]:
        result["warnings"].append(
            f"Amazon 搜索未解析到价格样本（{getattr(agent.amazon, 'last_error', '') or '无结果'}）"
        )

    offers: list[dict[str, Any]] = []
    if agent.supplier is None:
        result["warnings"].append("未配置 1688 供应商爬虫，无法推导参考成本")
    else:
        try:
            def _fetch_offers() -> list[dict[str, Any]] | None:
                rows = list(agent.supplier.search(keyword, supplier_max_results) or [])
                return rows or None

            cached_offers, _ = agent._cached(
                ("supplier", keyword, supplier_max_results), _fetch_offers, refresh=False
            )
            offers = list(cached_offers or [])
        except Exception as exc:  # noqa: BLE001
            result["warnings"].append(f"1688 采集失败：{type(exc).__name__}: {exc}")
        if offers:
            analysis = analyze_suppliers(offers, keyword=keyword)
            median_cny = analysis.data.get("median_price")
            if median_cny is not None:
                cost_usd = quantize_cent(to_decimal(median_cny) / fx)
                result["unit_cost_usd"] = str(cost_usd)
                sample_titles = [
                    str(x.get("product_title") or "")[:60]
                    for x in (analysis.data.get("suppliers") or [])[:3]
                    if x.get("product_title")
                ]
                result["cost_basis"] = {
                    "source": "1688 频道页报价中位数 ÷ 汇率",
                    "supplier_count": analysis.data.get("supplier_count"),
                    "median_cny": median_cny,
                    "median_usd": str(cost_usd),
                    "price_range_cny": analysis.data.get("price_range"),
                    "fx_cny_per_usd": str(fx),
                    "sample_titles": sample_titles,
                    "excludes": "头程运费与关税在利润规则表中另行计费",
                }
                if result["price_usd"]:
                    price_dec = to_decimal(result["price_usd"])
                    if price_dec > 0 and cost_usd / price_dec < Decimal("0.03"):
                        result["warnings"].append(
                            f"1688 成本中位数仅占市场售价的 {cost_usd / price_dec * 100:.2f}%，"
                            "可能匹配到配件/耗材或不同规格商品；请核对下方样例标题后再使用"
                        )
            else:
                result["warnings"].append("1688 样本无可用报价，无法推导参考成本")
        elif not any("1688" in w for w in result["warnings"]):
            result["warnings"].append(
                f"1688 频道页未返回可用报价（{getattr(agent.supplier, 'last_error', '') or '无结果'}）"
            )

    return result
