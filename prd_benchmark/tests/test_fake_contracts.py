"""Exercise the fake on the real provider's wire format, without pilot cases."""

from __future__ import annotations

from backend.schemas import (
    CreateRunRequest,
    FindingStatus,
    OptimizerOutput,
    ReviewerOutput,
    ReviewRole,
    RevisionPriority,
)
from backend.scoring import build_evaluation, normalize_review
from prd_benchmark.config import PilotConfig
from prd_benchmark.fake_openai import FakeBehavior, fake_prd
from prd_benchmark.run_workflow import run_condition_b
from prd_benchmark.tests.helpers import recorded_provider


async def test_fake_reviews_and_optimizer_use_model_facing_contracts(
    config: PilotConfig,
) -> None:
    recorder, provider = recorded_provider(config, condition="B")
    draft = fake_prd({"user_idea": "用户可以重新查看自己收藏的记录。"})
    reviews = []
    for role in ReviewRole:
        response = await provider.generate_review(role=role, prd=draft, iteration=1)
        review = ReviewerOutput.model_validate(response.value)
        assert review.role == role and not review.resolutions
        assert "score" not in response.value and "feedback" not in response.value
        [finding] = review.findings
        assert finding.evidence and finding.evidence in draft
        assert f"## {finding.section}\n" in draft
        scored = normalize_review(review, version=1)
        assert scored.score == 80
        reviews.append(scored)

    evaluation, _ = build_evaluation(*reviews, quality_threshold=85)
    override = "首版仅在桌面浏览器开放。"
    response = await provider.generate_revision_plan(
        evaluation=evaluation, iteration=1, user_override=override
    )
    plan = OptimizerOutput.model_validate(response.value)
    assert recorder.records[-1].node == "optimizer"
    # Inspect the raw output: the product would fill missing must_fix items
    # itself, so assertions on a persisted plan alone could miss a broken fake.
    sources = {tuple(item.source_finding_ids): item for item in plan.items}
    assert len(plan.items) == len(sources) == len(evaluation.combined_feedback) + 1
    for finding in evaluation.combined_feedback:
        item = sources[(finding.finding_id,)]
        assert item.target_sections == [finding.section]
        assert item.required_change == finding.recommendation
        assert item.priority == RevisionPriority.HIGH
    assert sources[("user",)].required_change == override


async def test_repaired_second_round_resolves_the_actual_first_round_findings(
    config: PilotConfig,
) -> None:
    recorder, provider = recorded_provider(
        config, FakeBehavior(invalid_review_calls={4, 5, 6}), condition="B"
    )
    result = await run_condition_b(
        CreateRunRequest(user_idea="用户可以重新查看自己收藏的记录。"),
        provider,
        model=config.model,
        condition=config.conditions.B,
    )
    assert result.status == "COMPLETED"
    repairs = [(c.role, c.version) for c in recorder.records if c.node == "repair"]
    assert len(repairs) == len(ReviewRole)
    assert set(repairs) == {(role.value, 2) for role in ReviewRole}
    first, revised = result.snapshot.versions
    assert first.evaluation is not None and revised.evaluation is not None
    assert not revised.evaluation.combined_feedback
    resolutions = revised.evaluation.finding_resolutions
    assert {r.finding_id for r in resolutions} == {
        f.finding_id for f in first.evaluation.combined_feedback
    }
    assert all(r.status == FindingStatus.RESOLVED for r in resolutions)
    assert all(r.note and r.note in revised.content for r in resolutions)


async def test_repair_without_document_context_does_not_invent_sources(
    config: PilotConfig,
) -> None:
    _, provider = recorded_provider(config, condition="B")
    response = await provider.repair_structured(
        kind="review",
        role=ReviewRole.UX,
        raw_value="{",
        validation_error="invalid JSON",
    )
    review = ReviewerOutput.model_validate(response.value)
    assert review.role == ReviewRole.UX and not review.findings
    response = await provider.repair_structured(
        kind="revision_plan", raw_value=None, validation_error="expected an object"
    )
    plan = OptimizerOutput.model_validate(response.value)
    assert not plan.items and not plan.declined_findings
