"""In-process, scripted stand-in for an OpenAI-compatible endpoint.

Used for dry runs and tests. It exercises the product's real
``OpenAICompatibleLLMProvider`` (prompt assembly, streaming, finish-reason and
end-marker validation, structured parsing) without any network access. Its
documents are deliberately generic: they prove the pipeline works and say
nothing about PRD quality.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from backend.prd_document import PRD_COMPLETION_MARKER
from backend.providers.mock import mock_review_output
from backend.schemas import (
    ChangeType,
    FeedbackSeverity,
    FindingCategory,
    FindingInput,
    FindingStatus,
    OptimizerOutput,
    ResolutionInput,
    ReviewerOutput,
    ReviewRole,
    RevisionItemInput,
    RevisionPriority,
)
from prd_benchmark.recording import classify, parse_payload

FAKE_MODEL_ID = "deepseek-flash"

# Scripted defects in our generic first draft, not claims about a pilot case.
_BLOCKERS = {
    ReviewRole.TECH: FindingInput(
        title="重复提交未处理",
        severity=FeedbackSeverity.MUST_FIX,
        category=FindingCategory.DATA_INTEGRITY,
        section="功能需求",
        evidence="按上述需求实现核心流程。",
        problem="核心流程没有说明重复提交的处理规则。",
        user_impact="重试可能产生两条记录。",
        recommendation="相同请求重复提交时返回首次处理结果。",
    ),
    ReviewRole.UX: FindingInput(
        title="失败后没有反馈",
        severity=FeedbackSeverity.MUST_FIX,
        category=FindingCategory.STATE_FEEDBACK,
        section="功能需求",
        evidence="按上述需求实现核心流程。",
        problem="核心流程没有描述提交失败时的界面。",
        user_impact="用户不知道操作是否成功，也无法恢复。",
        recommendation="提交失败时保留输入、显示原因并提供重试操作。",
    ),
    ReviewRole.BIZ: FindingInput(
        title="核心交付范围不清",
        severity=FeedbackSeverity.MUST_FIX,
        category=FindingCategory.SCOPE_PRIORITY,
        section="验收标准",
        evidence="核心流程可以端到端完成。",
        problem="验收没有区分首发所需和可延后的能力。",
        user_impact="团队无法决定哪些需求必须随首版交付。",
        recommendation="首发仅验收核心流程，扩展能力延后。",
    ),
}


@dataclass
class FakeBehavior:
    response_model: str | None = FAKE_MODEL_ID
    include_cache_fields: bool = True
    raise_on_call: dict[int, BaseException] = field(default_factory=dict)
    unfinished_generator_calls: set[int] = field(default_factory=set)
    invalid_review_calls: set[int] = field(default_factory=set)
    review_scores: dict[int, int] = field(default_factory=lambda: {1: 80})
    default_review_score: int = 90
    must_fix_iterations: set[int] = field(default_factory=lambda: {1})
    chunk_size: int = 160
    delay_seconds: float = 0.0


def fake_prd(payload: dict[str, Any]) -> str:
    baseline = payload.get("baseline_prd")
    if isinstance(baseline, str) and baseline:
        # Our optimizer only updates existing headings. Untargeted sections
        # remain intact; resolution notes can point to actual revised text.
        sections = baseline.split("\n\n## ")
        for item in (payload.get("revision_plan") or {}).get("items", []):
            for i, section in enumerate(sections[1:], 1):
                if section.partition("\n")[0] in item["target_sections"]:
                    rule = item["required_change"]
                    if rule not in section:
                        sections[i] += f"\n- {rule}"
        body = "\n\n## ".join(sections)
    else:
        body = "\n\n".join(
            [
                "# 产品需求文档（模拟输出）",
                f"## 背景与目标\n\n{payload.get('user_idea') or ''}",
                f"## 目标用户\n\n{payload.get('target_audience') or '未提供'}",
                f"## 约束\n\n{payload.get('user_constraints') or '未提供'}",
                "## 功能需求\n\n1. 按上述需求实现核心流程。",
                "## 验收标准\n\n- 核心流程可以端到端完成。",
            ]
        )
    return body


def _usage(behavior: FakeBehavior, messages: Any, text: str) -> dict[str, int]:
    prompt = max(1, len(json.dumps(messages, ensure_ascii=False)) // 3)
    completion = max(1, len(text) // 2)
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if behavior.include_cache_fields:
        usage["prompt_cache_hit_tokens"] = prompt // 2
        usage["prompt_cache_miss_tokens"] = prompt - prompt // 2
    return usage


class _FakeStream:
    def __init__(self, chunks: list[dict[str, Any]], delay: float) -> None:
        self._chunks = iter(chunks)
        self._delay = delay
        self.closed = False

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if self._delay:
            await asyncio.sleep(self._delay)
        try:
            return next(self._chunks)
        except StopIteration:
            raise StopAsyncIteration from None

    async def close(self) -> None:
        self.closed = True


class _Completions:
    def __init__(self, owner: FakeOpenAIClient) -> None:
        self._owner = owner

    async def create(self, **kwargs: Any) -> Any:
        return await self._owner.create(**kwargs)


class _Chat:
    def __init__(self, owner: FakeOpenAIClient) -> None:
        self.completions = _Completions(owner)


class FakeOpenAIClient:
    def __init__(self, behavior: FakeBehavior | None = None) -> None:
        self.behavior = behavior or FakeBehavior()
        self.chat = _Chat(self)
        self.calls = 0
        self.generator_calls = 0
        self.reviewer_calls = 0

    def _model_field(self) -> dict[str, str]:
        model = self.behavior.response_model
        return {} if model is None else {"model": model}

    async def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        failure = self.behavior.raise_on_call.get(self.calls)
        if failure is not None:
            raise failure
        node, role, _ = classify(kwargs)
        payload = parse_payload(kwargs)
        if kwargs.get("stream"):
            self.generator_calls += 1
            return self._stream(kwargs, payload)
        if self.behavior.delay_seconds:
            await asyncio.sleep(self.behavior.delay_seconds)
        if node.endswith("_reviewer"):
            self.reviewer_calls += 1
            value = self._review(ReviewRole(role), payload)
            if self.reviewer_calls in self.behavior.invalid_review_calls:
                # Keep the actual round's scores, findings and resolutions so
                # the repair request can fix the shape without replaying v1.
                value["unexpected"] = True
        elif node == "optimizer":
            value = self._plan(payload)
        elif node == "repair":
            model = ReviewerOutput if payload["kind"] == "review" else OptimizerOutput
            raw = payload["invalid_value"]
            fields = raw if isinstance(raw, dict) else {}
            try:
                value = model.model_validate(
                    {key: fields[key] for key in model.model_fields if key in fields}
                ).model_dump(mode="json")
            except ValidationError:
                # A repair prompt has no PRD or finding list. If the response
                # cannot be salvaged, don't invent evidence, IDs or a round.
                if model is ReviewerOutput:
                    value = mock_review_output(
                        ReviewRole(role),
                        score=self.behavior.default_review_score,
                        findings=[],
                        summary="模拟评审结构修复。",
                    )
                else:
                    value = OptimizerOutput(
                        objective="模拟修订计划结构修复。"
                    ).model_dump(mode="json")
        else:
            raise ValueError("Unrecognized fake benchmark request")
        text = json.dumps(value, ensure_ascii=False)
        return {
            **self._model_field(),
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": _usage(self.behavior, kwargs.get("messages"), text),
        }

    def _stream(self, kwargs: dict[str, Any], payload: dict[str, Any]) -> _FakeStream:
        text = fake_prd(payload)
        if self.generator_calls not in self.behavior.unfinished_generator_calls:
            text = f"{text}\n\n{PRD_COMPLETION_MARKER}"
        size = self.behavior.chunk_size
        pieces = [text[i : i + size] for i in range(0, len(text), size)]
        chunks: list[dict[str, Any]] = [
            {
                **self._model_field(),
                "choices": [{"delta": {"content": piece}, "finish_reason": None}],
            }
            for piece in pieces
        ]
        chunks.append(
            {
                **self._model_field(),
                "choices": [{"delta": {}, "finish_reason": "stop"}],
            }
        )
        chunks.append(
            {
                **self._model_field(),
                "choices": [],
                "usage": _usage(self.behavior, kwargs.get("messages"), text),
            }
        )
        return _FakeStream(chunks, self.behavior.delay_seconds)

    def _review(self, role: ReviewRole, payload: dict[str, Any]) -> dict[str, Any]:
        iteration = payload["iteration"]
        score = self.behavior.review_scores.get(
            iteration, self.behavior.default_review_score
        )
        blocker = _BLOCKERS[role]
        blocking = iteration in self.behavior.must_fix_iterations
        resolutions = []
        for previous in payload.get("previous_findings", []):
            rule = previous["recommendation"]
            resolved = not blocking and rule in payload["prd"]
            resolutions.append(
                ResolutionInput(
                    finding_id=previous["finding_id"],
                    status=FindingStatus.RESOLVED
                    if resolved
                    else FindingStatus.UNRESOLVED,
                    note=rule[:600] if resolved else "本轮未关闭该问题。",
                )
            )
        findings = [blocker] if blocking and blocker.evidence in payload["prd"] else []
        return mock_review_output(
            role,
            score=score,
            summary=f"模拟 {role} 评审，第 {iteration} 轮。",
            findings=findings,
            resolutions=resolutions,
        )

    @staticmethod
    def _plan(payload: dict[str, Any]) -> dict[str, Any]:
        priorities = {
            FeedbackSeverity.MUST_FIX: RevisionPriority.HIGH,
            FeedbackSeverity.SHOULD_FIX: RevisionPriority.MEDIUM,
            FeedbackSeverity.OPTIONAL: RevisionPriority.LOW,
        }
        items = [
            RevisionItemInput(
                change_type=ChangeType.UPDATE,
                source_finding_ids=[finding["finding_id"]],
                target_sections=[finding["section"]],
                issue=finding["title"],
                reason=finding["user_impact"],
                required_change=finding["recommendation"],
                expected_result=f"可在「{finding['section']}」中验证新规则。",
                priority=priorities[FeedbackSeverity(finding["severity"])],
            )
            for finding in payload["findings"]
        ]
        if override := payload.get("user_override"):
            items.append(
                RevisionItemInput(
                    change_type=ChangeType.UPDATE,
                    source_finding_ids=["user"],
                    target_sections=["约束"],
                    issue="用户要求调整约束。",
                    reason="按用户的补充要求修订。",
                    required_change=override,
                    expected_result="约束包含用户要求的变更。",
                    priority=RevisionPriority.HIGH,
                )
            )
        return OptimizerOutput(objective="修订受影响的章节。", items=items).model_dump(
            mode="json"
        )
