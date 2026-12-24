"""知识规则适用性核验、冲突处理与引用支持性核验（FR-078~FR-081；§9.5.2、§9.5.3）。

- 规则必须同时满足：published（可信元数据）、当前生效、适用范围匹配、版本与来源可核验；
- draft / withdrawn / 缺失 status 均不可用；缺失或非法日期/版本/来源 → needs_review；
- 同主题存在无法消除的冲突时停止自动建议并列出冲突；
- 引用必须来自 hits 的 source 与 section，引用原文须落在命中内容中，且原文要支持当前结论类型；
- score 是相似度，不代表正确率。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Sequence

_CLAIM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "completed": ("已退款", "退款完成", "已到账", "已打款", "退款已成功"),
    "guarantee": ("保证到账", "保证退款", "一定到账", "承诺到账", "承诺退款"),
}
# 「可申请」类：允许 "可在签收后 30 天内申请退款" 这类插入时间的表述；排除「不可申请」
_ELIGIBILITY_PATTERN = re.compile(r"(?<!不)(?:可以|可|允许|支持)[^。；;\n]{0,16}申请")
# 「已批准」类：须是已发生事实；排除「需/待/须 审核通过」以及「审核通过后…」的条件表述
_APPROVAL_PATTERN = re.compile(
    r"(?:已批准|已同意退款|(?<!需)(?<!待)(?<!须)(?:审核通过|审批通过)(?!后))"
)


def _norm_space(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _parse_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _scope_matches(allowed: Sequence[str], actual: str | None) -> bool:
    if not allowed:
        return True
    if actual is None:
        return False
    target = actual.strip().casefold()
    return any(item.strip().casefold() == target for item in allowed)


@dataclass(frozen=True)
class RuleContext:
    as_of: Any  # date | ISO str
    platform: str | None = None
    region: str | None = None
    category: str | None = None

    @property
    def as_of_date(self) -> date:
        parsed = _parse_iso_date(self.as_of)
        if parsed is None:
            raise ValueError(f"as_of 不是合法日期: {self.as_of!r}")
        return parsed


@dataclass(frozen=True)
class RuleMeta:
    rule_id: str
    name: str
    status: str | None
    effective_from: Any | None
    effective_to: Any | None = None
    regions: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()
    version: str | None = None
    source: str | None = None
    topic: str | None = None
    content: str = ""


@dataclass(frozen=True)
class RuleApplicability:
    applicable: bool
    needs_review: bool
    reasons: tuple[str, ...]


def evaluate_rule_applicability(rule: RuleMeta, context: RuleContext) -> RuleApplicability:
    as_of = context.as_of_date
    reasons: list[str] = []
    needs_review = False

    status = (rule.status or "").strip().lower()
    if not status:
        reasons.append("missing_status")
        needs_review = True
    elif status != "published":
        reasons.append(f"status_{status}")

    eff_from = _parse_iso_date(rule.effective_from)
    if eff_from is None:
        reasons.append("missing_or_invalid_effective_from")
        needs_review = True
    elif eff_from > as_of:
        reasons.append("not_yet_effective")

    if rule.effective_to is not None and str(rule.effective_to).strip() != "":
        eff_to = _parse_iso_date(rule.effective_to)
        if eff_to is None:
            reasons.append("invalid_effective_to")
            needs_review = True
        elif as_of > eff_to:
            reasons.append("expired")

    if not (rule.version or "").strip():
        reasons.append("missing_version")
        needs_review = True
    if not (rule.source or "").strip():
        reasons.append("missing_source")
        needs_review = True

    if not _scope_matches(rule.regions, context.region):
        reasons.append("region_mismatch")
    if not _scope_matches(rule.categories, context.category):
        reasons.append("category_mismatch")
    if not _scope_matches(rule.platforms, context.platform):
        reasons.append("platform_mismatch")

    if status and status != "published":
        needs_review = False  # draft / withdrawn / 其他明确非发布状态：直接过滤，不进入待审
    return RuleApplicability(applicable=not reasons, needs_review=needs_review, reasons=tuple(reasons))


@dataclass(frozen=True)
class RuleConflict:
    topic: str
    rule_ids: tuple[str, ...]
    versions: tuple[str, ...]
    sources: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class RuleSelection:
    usable: tuple[RuleMeta, ...]
    excluded: tuple[RuleMeta, ...]
    needs_review: tuple[RuleMeta, ...]
    conflicts: tuple[RuleConflict, ...]
    stop_auto_suggestion: bool


def select_applicable_rules(rules: Sequence[RuleMeta], context: RuleContext) -> RuleSelection:
    provisional: list[RuleMeta] = []
    excluded: list[RuleMeta] = []
    review: list[RuleMeta] = []
    for rule in rules:
        result = evaluate_rule_applicability(rule, context)
        if result.applicable:
            provisional.append(rule)
        elif result.needs_review:
            review.append(rule)
        else:
            excluded.append(rule)

    by_topic: dict[str, list[RuleMeta]] = {}
    for rule in provisional:
        topic = (rule.topic or "").strip()
        if topic:
            by_topic.setdefault(topic, []).append(rule)

    conflicts: list[RuleConflict] = []
    conflicted: set[str] = set()
    for topic, group in by_topic.items():
        if len(group) < 2:
            continue
        signatures = {(rule.version or "", rule.source or "", rule.content.strip()) for rule in group}
        if len(signatures) <= 1:
            continue  # 同主题同版本同内容：重复条目，不算冲突
        rule_ids = tuple(r.rule_id for r in group)
        versions = tuple(sorted({(r.version or "") for r in group}))
        sources = tuple(sorted({(r.source or "") for r in group}))
        conflicts.append(
            RuleConflict(
                topic=topic,
                rule_ids=rule_ids,
                versions=versions,
                sources=sources,
                message=(
                    f"同主题「{topic}」存在无法消除的规则冲突（规则 {', '.join(rule_ids)}；"
                    f"版本 {', '.join(versions)}；来源 {', '.join(sources)}）：停止自动建议，需人工确认"
                ),
            )
        )
        conflicted.update(rule_ids)

    usable = tuple(r for r in provisional if r.rule_id not in conflicted)
    review_ids = {r.rule_id for r in review}
    for rule in provisional:
        if rule.rule_id in conflicted and rule.rule_id not in review_ids:
            review.append(rule)
    return RuleSelection(
        usable=usable,
        excluded=tuple(excluded),
        needs_review=tuple(review),
        conflicts=tuple(conflicts),
        stop_auto_suggestion=bool(conflicts),
    )


# --------------------------------------------------------------------------- 引用核验
@dataclass(frozen=True)
class KnowledgeHit:
    id: str
    source: str
    section: str
    text: str
    version: str | None = None
    role: str | None = None
    score: float | None = None


@dataclass(frozen=True)
class Citation:
    source: str
    section: str
    quote: str


@dataclass(frozen=True)
class CitationVerification:
    verified: bool
    supported: bool
    reason: str | None
    hit_id: str | None
    source: str | None
    section: str | None


def verify_citation(
    citation: Citation, hits: Sequence[KnowledgeHit], *, claim_kind: str = "general"
) -> CitationVerification:
    """核验引用：存在性（hits 的 source+section）→ 原文匹配 → 结论类型是否被原文支持。

    claim_kind: eligibility（可申请）/ approval（已批准）/ completed（已完成/已退款）/
                guarantee（保证到账）/ general（一般事实）。
    """
    if claim_kind not in {"general", "eligibility", "approval", *_CLAIM_KEYWORDS}:
        raise ValueError(f"未知 claim_kind: {claim_kind!r}")
    quote = _norm_space(citation.quote)
    matching_hits = [
        hit
        for hit in hits
        if _norm_space(hit.source).casefold() == _norm_space(citation.source).casefold()
        and _norm_space(hit.section).casefold() == _norm_space(citation.section).casefold()
    ]
    if not matching_hits:
        return CitationVerification(
            False, False, "引用来源/章节不在检索 hits 中（不可作为证据）", None, citation.source, citation.section
        )
    if not quote:
        return CitationVerification(False, False, "引用原文为空", None, citation.source, citation.section)

    hit = next((h for h in matching_hits if quote in _norm_space(h.text)), None)
    if hit is None:
        return CitationVerification(
            False, False, "引用原文不在该来源/章节的命中内容中（疑似编造引用）", None, citation.source, citation.section
        )
    if claim_kind == "general":
        return CitationVerification(True, True, None, hit.id, hit.source, hit.section)

    hit_text = _norm_space(hit.text)
    if claim_kind == "eligibility":
        supported = _ELIGIBILITY_PATTERN.search(hit_text) is not None
    elif claim_kind == "approval":
        supported = _APPROVAL_PATTERN.search(hit_text) is not None
    else:
        supported = any(keyword in hit_text for keyword in _CLAIM_KEYWORDS[claim_kind])
    if supported:
        return CitationVerification(True, True, None, hit.id, hit.source, hit.section)
    return CitationVerification(
        True,
        False,
        f"引用原文存在，但不支持「{claim_kind}」类结论（如仅说明可申请，不能推出已批准/已退款/保证到账）",
        hit.id,
        hit.source,
        hit.section,
    )
