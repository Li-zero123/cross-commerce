import pytest

from src.rules.after_sales import calculate_return_rate
from src.rules.knowledge import (
    Citation,
    KnowledgeHit,
    RuleContext,
    RuleMeta,
    evaluate_rule_applicability,
    select_applicable_rules,
    verify_citation,
)


def test_acc037_return_rates_and_low_sample_protection():
    jia = calculate_return_rate(10, 200)
    assert jia.known and jia.rate_pct == 5.00 and jia.low_sample is False
    assert jia.quality_judgement_allowed is True

    yi = calculate_return_rate(10, 20)
    assert yi.known and yi.rate_pct == 50.00
    assert yi.low_sample is True and yi.quality_judgement_allowed is False
    assert "RET-002" in (yi.note or "")

    bing = calculate_return_rate(10, None)
    assert bing.known is False and bing.rate_pct is None
    assert bing.display_rate == "未知"
    assert "不补 0" in (bing.note or "")
    assert bing.quality_judgement_allowed is False

    zero_den = calculate_return_rate(10, 0)
    assert zero_den.known is False and zero_den.rate_pct is None


def test_return_rate_custom_threshold():
    result = calculate_return_rate(3, 30, min_fulfilled_qty=20)
    assert result.rate_pct == 10.00 and result.low_sample is False


def _rule(**overrides):
    base = dict(
        rule_id="R-1", name="退货规则", status="published", effective_from="2026-01-01",
        regions=("US",), categories=("apparel",), platforms=("amazon",),
        version="2", source="policy-center", topic="returns", content="30 天可申请退款",
    )
    base.update(overrides)
    return RuleMeta(**base)


def _ctx(**overrides):
    base = dict(as_of="2026-12-24", platform="amazon", region="US", category="apparel")
    base.update(overrides)
    return RuleContext(**base)


def test_published_effective_matching_rule_is_applicable():
    result = evaluate_rule_applicability(_rule(), _ctx())
    assert result.applicable is True and result.needs_review is False and result.reasons == ()


@pytest.mark.parametrize("status", ["draft", "withdrawn", "review"])
def test_unpublished_statuses_are_excluded(status):
    result = evaluate_rule_applicability(_rule(status=status), _ctx())
    assert result.applicable is False and result.needs_review is False
    assert f"status_{status}" in result.reasons


def test_missing_status_needs_review_and_self_claim_not_trusted():
    result = evaluate_rule_applicability(_rule(status=None), _ctx())
    assert result.applicable is False and result.needs_review is True
    assert "missing_status" in result.reasons


def test_scope_and_validity_window_checks():
    assert "not_yet_effective" in evaluate_rule_applicability(_rule(effective_from="2027-01-01"), _ctx()).reasons
    expired = evaluate_rule_applicability(_rule(effective_to="2026-06-30"), _ctx())
    assert expired.applicable is False and "expired" in expired.reasons
    region = evaluate_rule_applicability(_rule(), _ctx(region="EU"))
    assert region.applicable is False and region.needs_review is False and "region_mismatch" in region.reasons
    category = evaluate_rule_applicability(_rule(), _ctx(category="electronics"))
    assert "category_mismatch" in category.reasons
    platform = evaluate_rule_applicability(_rule(), _ctx(platform="shopee"))
    assert "platform_mismatch" in platform.reasons


def test_missing_metadata_needs_review():
    missing_version = evaluate_rule_applicability(_rule(version=None), _ctx())
    assert missing_version.needs_review is True and "missing_version" in missing_version.reasons
    missing_from = evaluate_rule_applicability(_rule(effective_from=None), _ctx())
    assert missing_from.needs_review is True and "missing_or_invalid_effective_from" in missing_from.reasons
    bad_to = evaluate_rule_applicability(_rule(effective_to="长期"), _ctx())
    assert bad_to.needs_review is True and "invalid_effective_to" in bad_to.reasons


def test_conflicting_rules_stop_auto_suggestion():
    rules = [
        _rule(rule_id="R-1", version="2", content="30 天可申请退款"),
        _rule(rule_id="R-2", version="3", content="15 天可申请退款", source="policy-center-v2"),
        _rule(rule_id="R-3", status="draft", version="4"),
    ]
    selection = select_applicable_rules(rules, _ctx())
    assert selection.stop_auto_suggestion is True
    assert len(selection.conflicts) == 1
    conflict = selection.conflicts[0]
    assert conflict.topic == "returns" and set(conflict.rule_ids) == {"R-1", "R-2"}
    assert "停止自动建议" in conflict.message
    assert selection.usable == ()
    assert "R-3" in {r.rule_id for r in selection.excluded}


def test_duplicate_same_content_is_not_conflict():
    rules = [
        _rule(rule_id="R-1", version="2", content="同一内容"),
        _rule(rule_id="R-2", version="2", content="同一内容"),
    ]
    selection = select_applicable_rules(rules, _ctx())
    assert selection.conflicts == () and selection.stop_auto_suggestion is False
    assert len(selection.usable) == 2


def _hits():
    return [
        KnowledgeHit(
            id="h1", source="Amazon退货政策.pdf", section="3.2 退款申请",
            text="买家可在签收后 30 天内申请退款，退款需审核通过后原路退回。", version="v2", score=0.82,
        ),
        KnowledgeHit(
            id="h2", source="平台通用规则.pdf", section="1.1",
            text="平台规则：允许申请退款，审核后原路退回。", version="v1", score=0.61,
        ),
        KnowledgeHit(
            id="h3", source="工单系统", section="退款进度",
            text="订单 SO-1 的退款申请已审核通过，退款将原路退回。", version="v1", score=0.95,
        ),
    ]


def test_citation_must_come_from_hits_source_and_section():
    bad_source = verify_citation(Citation("不存在的文档", "3.2 退款申请", "申请退款"), _hits(), claim_kind="eligibility")
    assert bad_source.verified is False and bad_source.supported is False
    assert "不在检索 hits 中" in (bad_source.reason or "")
    bad_quote = verify_citation(Citation("Amazon退货政策.pdf", "3.2 退款申请", "退款立即到账"), _hits(), claim_kind="eligibility")
    assert bad_quote.verified is False
    assert "疑似编造" in (bad_quote.reason or "")


def test_citation_eligibility_supported_but_approval_and_guarantee_not():
    eligible = verify_citation(
        Citation("Amazon退货政策.pdf", "3.2 退款申请", "买家可在签收后 30 天内申请退款"), _hits(), claim_kind="eligibility"
    )
    assert eligible.verified is True and eligible.supported is True and eligible.hit_id == "h1"
    for kind in ("approval", "completed", "guarantee"):
        result = verify_citation(
            Citation("Amazon退货政策.pdf", "3.2 退款申请", "买家可在签收后 30 天内申请退款"), _hits(), claim_kind=kind
        )
        assert result.verified is True
        assert result.supported is False, kind
        assert "不支持" in (result.reason or "")
    # 政策文本中的「需审核通过后…」只是条件表述，不构成「已批准」事实
    conditional = verify_citation(
        Citation("Amazon退货政策.pdf", "3.2 退款申请", "退款需审核通过后原路退回"), _hits(), claim_kind="approval"
    )
    assert conditional.verified is True and conditional.supported is False
    # 只有工单等明确写明「已审核通过」的事实记录才支持「已批准」类结论
    approval = verify_citation(
        Citation("工单系统", "退款进度", "退款申请已审核通过"), _hits(), claim_kind="approval"
    )
    assert approval.verified is True and approval.supported is True and approval.hit_id == "h3"


def test_general_claim_and_invalid_inputs():
    general = verify_citation(Citation("平台通用规则.pdf", "1.1", "允许申请退款"), _hits())
    assert general.verified is True and general.supported is True
    with pytest.raises(ValueError):
        verify_citation(Citation("平台通用规则.pdf", "1.1", "允许申请退款"), _hits(), claim_kind="unknown_kind")
