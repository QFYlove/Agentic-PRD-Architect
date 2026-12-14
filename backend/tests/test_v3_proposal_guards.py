"""Model-input, decision and replay guards for targeted optimisation."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from backend.tests.helpers import make_settings
from backend.v3.base import Conflict, Invalid
from backend.v3.document import Documents
from backend.v3.explore import Requirements
from backend.v3.jobs import JobManager
from backend.v3.mock import MockGateway
from backend.v3.models import (
    ChangeState,
    Depth,
    EntryMode,
    Finding,
    FindingStatus,
    JobStatus,
    PRDSection,
    Proposal,
    ProposalStatus,
    SectionOrigin,
)
from backend.v3.optimize import Optimizer
from backend.v3.review import Reviews
from backend.v3.store import ProjectStore


@dataclass
class Workspace:
    optimizer: Optimizer
    gateway: MockGateway
    project_id: str
    target: PRDSection
    other: PRDSection
    unrelated: PRDSection
    finding: Finding

    async def propose(
        self, response: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    ) -> Proposal:
        if response is not None:
            self.gateway.responses["optimize"] = response
        job = self.optimizer.start_optimize(self.project_id)
        done = await self.optimizer.jobs.wait(job.id)
        assert done.status is JobStatus.SUCCEEDED, done.error
        return self.optimizer.proposals(self.project_id)[0]

    def change(self, section: str, kind: str = "UPDATE") -> dict[str, Any]:
        return {
            "section": section,
            "change_type": kind,
            "new_title": "补充说明" if kind == "ADD" else None,
            "after": "可观察的验收结果。",
            "reason": "补全已采纳意见涉及的说明。",
            "finding_codes": [self.finding.code],
        }


@pytest.fixture
async def workspace() -> AsyncIterator[Workspace]:
    store = ProjectStore(":memory:")
    mock = MockGateway()
    jobs = JobManager(store=store, gateway=mock, settings=make_settings())
    docs = Documents(store, jobs)
    optimizer = Optimizer(store, jobs, docs)
    reviews = Reviews(store, jobs, docs)
    text = (
        "# 示例\n## 验收标准\n核心流程可以完成。\n"
        "## 补充约定\n与验收保持一致。\n## 价格\n价格不变。"
    )
    try:
        project, _ = Requirements(store, jobs).create_project(
            text=text, entry_mode=EntryMode.REVIEW, name=None, depth=Depth.BRIEF
        )
        target, other, unrelated = docs.import_prd(project, text)
        other.depends = [target.num]
        store.update(other)
        job = reviews.start_review(project.id, None)
        assert (await jobs.wait(job.id)).status is JobStatus.SUCCEEDED
        finding = next(
            f for f in reviews.findings(project.id) if f.reviewer == "product"
        )
        finding = reviews.decide(finding.id, FindingStatus.ACCEPTED, None)
        yield Workspace(optimizer, mock, project.id, target, other, unrelated, finding)
    finally:
        await jobs.shutdown()
        store.close()


@pytest.mark.parametrize("kind", ["UPDATE", "ADD", "REMOVE", "CONSOLIDATE"])
async def test_snapshot_is_from_model_dispatch_not_model_return(
    workspace: Workspace, kind: str
) -> None:
    w = workspace
    service = w.optimizer
    target = w.target
    human_text = target.body + "\n人工补充的限制。"

    def edit_while_in_flight(payload: dict[str, Any]) -> dict[str, Any]:
        original = next(s for s in payload["sections"] if s["code"] == target.code)
        assert (original["row_version"], original["body"]) == (
            target.row_version,
            target.body,
        )
        service.documents.save_section(
            target.id, row_version=target.row_version, body=human_text, title=None
        )
        return {"objective": "过时的提案", "changes": [w.change(target.num, kind)]}

    proposal = await w.propose(edit_while_in_flight)
    (change,) = proposal.changes
    assert change.before == ("" if kind == "ADD" else target.body)
    assert change.base_row_version == target.row_version
    assert change.human_section
    result = service.apply(proposal.id, [change.id])
    assert result["applied"] == [] and result["conflicts"] == [change.id]
    assert result["version"] is None
    assert service.documents.owned_section(target.id).body == human_text
    assert len(service.sections(w.project_id)) == 3
    assert service.proposal(proposal.id).changes == [change]  # Keep candidate diff.


@pytest.mark.parametrize("kind", ["UPDATE", "ADD", "REMOVE"])
async def test_withdrawn_or_amended_decision_blocks_writes(
    workspace: Workspace, kind: str
) -> None:
    w = workspace
    service = w.optimizer
    proposal = await w.propose(
        lambda _: {
            "objective": "保护已改决定",
            "changes": [w.change(w.target.code, kind)],
        }
    )
    (change,) = proposal.changes
    before = service.sections(w.project_id)
    reviews = Reviews(service.store, service.jobs, service.documents)
    for status, note in [
        (FindingStatus.REJECTED, None),
        (FindingStatus.MODIFIED, "换个改法"),
    ]:
        reviews.decide(w.finding.id, status, note)
        result = service.apply(proposal.id, [change.id])
        assert result["conflicts"] == [change.id] and not result["applied"]
        assert result["version"] is None
        assert service.finding_by_code(w.project_id, w.finding.code).status == status
        assert service.sections(w.project_id) == before


async def test_outline_only_anchors_and_invented_codes_are_not_permission(
    workspace: Workspace,
) -> None:
    w = workspace

    def response(payload: dict[str, Any]) -> dict[str, Any]:
        assert w.unrelated.code not in {s["code"] for s in payload["sections"]}
        assert w.unrelated.code in {s["code"] for s in payload["outline"]}
        legitimate = w.change(w.target.code)
        return {
            "objective": "不扩大范围",
            "changes": [
                legitimate,
                w.change(w.unrelated.code, "REMOVE"),
                w.change(w.unrelated.num, "ADD"),
                w.change("S-9999"),
                legitimate | {"finding_codes": [w.finding.code, "FD-9999"]},
                legitimate | {"affected_sections": ["S-9999"]},
            ],
        }

    proposal = await w.propose(response)
    (change,) = proposal.changes
    assert change.section_code == w.target.code and change.finding_codes == [
        w.finding.code
    ]
    for ids in (None, [], [change.id, "not-from-this-proposal"]):
        with pytest.raises(Invalid):
            w.optimizer.apply(proposal.id, ids)
    assert w.optimizer.proposal(proposal.id).changes == [change]
    assert w.optimizer.documents.owned_section(w.target.id).body == w.target.body


@pytest.mark.parametrize("discard", [True, False])
async def test_partial_resolution_resume_discard_and_replays(
    workspace: Workspace, discard: bool
) -> None:
    w = workspace
    service = w.optimizer
    proposal = await w.propose(
        lambda _: {
            "objective": "同一意见分两章落实",
            "changes": [w.change(w.target.code), w.change(w.other.code)],
        }
    )
    first, second = proposal.changes
    url_id = proposal.id
    version = len(service.documents.versions(w.project_id))
    one = service.apply(url_id, [first.id, first.id])
    assert one["applied"] == [first.id] and one["version"] == version + 1
    assert one["findings"] == []
    assert (
        service.finding_by_code(w.project_id, w.finding.code).status
        == FindingStatus.ACCEPTED
    )
    after_first = service.documents.owned_section(w.target.id)
    assert after_first.origin is SectionOrigin.HUMAN and after_first.needs_recheck
    assert service.proposal(url_id).status is ProposalStatus.PARTIAL
    replay = service.apply(url_id, [first.id])
    assert not replay["applied"] and replay["version"] is None
    assert service.proposal(url_id).status is ProposalStatus.PARTIAL
    assert service.documents.owned_section(w.other.id).body == w.other.body
    if discard:
        dropped = service.discard(url_id)
        assert [c.state for c in dropped.changes] == [
            ChangeState.APPLIED,
            ChangeState.SKIPPED,
        ]
        assert dropped.status is ProposalStatus.DISCARDED
        assert service.discard(url_id) == dropped
        with pytest.raises(Conflict):
            service.apply(url_id, [second.id])
        assert service.documents.owned_section(w.other.id).body == w.other.body
        assert len(service.documents.versions(w.project_id)) == version + 1
    else:
        two = service.apply(url_id, [first.id, second.id])
        assert two["applied"] == [second.id] and two["version"] == version + 2
        assert two["findings"] == [w.finding.code]
        assert service.proposal(url_id).status is ProposalStatus.APPLIED
        assert service.apply(url_id, [second.id])["version"] is None
        assert len(service.documents.versions(w.project_id)) == version + 2
    assert service.documents.owned_section(w.target.id) == after_first


@pytest.mark.parametrize("kind", ["ADD", "REMOVE"])
async def test_selected_structural_change_is_applied_only_once(
    workspace: Workspace, kind: str
) -> None:
    w = workspace
    service = w.optimizer
    proposal = await w.propose(
        lambda _: {
            "objective": "显式确认的结构改动",
            "changes": [w.change(w.target.code, kind)],
        }
    )
    (change,) = proposal.changes
    assert service.apply(proposal.id, [change.id])["applied"] == [change.id]
    assert service.apply(proposal.id, [change.id])["version"] is None
    sections = service.sections(w.project_id)
    assert [s.body for s in sections if s.code in (w.other.code, w.unrelated.code)] == [
        w.other.body,
        w.unrelated.body,
    ]
    if kind == "ADD":
        assert len(sections) == 4 and sections[1].title == change.new_title
        assert sections[1].body == change.after and sections[0].body == w.target.body
    else:
        assert [s.code for s in sections] == [w.other.code, w.unrelated.code]


async def test_lost_conditional_write_does_not_mark_change_or_finding_applied(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = workspace
    service = w.optimizer
    proposal = await w.propose()
    (change,) = proposal.changes
    monkeypatch.setattr(service.store, "update_section_if_current", lambda *args: False)
    result = service.apply(proposal.id, [change.id])
    assert result["conflicts"] == [change.id] and result["version"] is None
    assert service.documents.owned_section(w.target.id).body == change.before
    assert (
        service.finding_by_code(w.project_id, w.finding.code).status
        == FindingStatus.ACCEPTED
    )
    assert service.proposal(proposal.id).changes == [change]
