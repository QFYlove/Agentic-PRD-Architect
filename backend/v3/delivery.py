"""Human publication points at a saved snapshot; exporting never publishes it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from backend.v3.base import Conflict
from backend.v3.document import Documents, snapshot_matches
from backend.v3.models import (
    PRD_REVIEWERS,
    Finding,
    FindingScope,
    FindingStatus,
    Job,
    JobKind,
    JobStatus,
    PRDSection,
    PRDVersion,
    Project,
    SectionStatus,
    Verification,
)
from backend.v3.quality import blocking

DeliveryAction = Literal[
    "wait", "complete", "decide", "requirements", "review", "publish"
]


@dataclass(frozen=True)
class DeliveryState:
    latest_version: int | None
    working_matches_published: bool
    publish_issue: str | None
    next_action: DeliveryAction

    def delivered(self, project: Project) -> bool:
        return (
            self.working_matches_published
            and self.latest_version == project.published_version
            and self.publish_issue is None
        )


def completed_sections(sections: list[PRDSection]) -> int:
    return sum(
        s.status is SectionStatus.DONE and bool(s.body.strip()) for s in sections
    )


class Delivery:
    def __init__(self, documents: Documents) -> None:
        self.docs = documents

    def state(
        self,
        project: Project,
        sections: list[PRDSection],
        findings: list[Finding],
        active: Job | None,
    ) -> DeliveryState:
        snapshots = self.docs.store.select(
            PRDVersion, "project_id = ?", (project.id,), order="number DESC LIMIT 1"
        )
        latest = snapshots[0] if snapshots else None
        markdown = self.docs.export_markdown(project.id) if latest else ""
        matches_latest = latest is not None and snapshot_matches(
            latest, sections, markdown
        )
        matches_published = False
        if project.published_version is not None:
            matches_published = (
                matches_latest
                if latest and latest.number == project.published_version
                else snapshot_matches(
                    self.docs.version(project.id, project.published_version),
                    sections,
                    markdown,
                )
            )
        action, issue = self._readiness(
            project, sections, findings, active, latest, matches_latest
        )
        return DeliveryState(
            latest.number if latest else None, matches_published, issue, action
        )

    def _readiness(
        self,
        project: Project,
        sections: list[PRDSection],
        findings: list[Finding],
        active: Job | None,
        latest: PRDVersion | None,
        matches_latest: bool,
    ) -> tuple[DeliveryAction, str | None]:
        if active is not None:
            return "wait", "请等待当前任务结束，再发布。"
        if (
            project.outline_confirmed_at is None
            or not sections
            or completed_sections(sections) != len(sections)
        ):
            return "complete", "请确认大纲并完成所有章节。"
        prd = [f for f in findings if f.scope is FindingScope.PRD]
        # A stale PRD blocker needs its evidence rechecked against the saved edit,
        # not another human decision on the old text. It still prevents publication.
        if blockers := blocking(
            [f for f in prd if f.status is not FindingStatus.STALE]
        ):
            return "decide", f"还有 {blockers} 个阻塞问题；采纳不等于解决。"
        if blocking([f for f in findings if f.scope is FindingScope.BASELINE]):
            return "requirements", "需求基线还有阻塞意见，请先处理。"
        if any(
            f.status in (FindingStatus.ACCEPTED, FindingStatus.MODIFIED) for f in prd
        ):
            return "decide", "有已采纳的意见尚未改入正文，请处理后发布。"
        if any(s.needs_recheck for s in sections) or any(
            f.status is FindingStatus.STALE
            or (
                f.status is FindingStatus.RESOLVED
                and f.verification is not Verification.RESOLVED
            )
            for f in prd
        ):
            return (
                "review",
                "修改已保存到草稿。发布前的全文审查会一起复查受影响的章节和意见。",
            )
        if any(f.status is FindingStatus.OPEN for f in prd):
            return "decide", "还有待决定的审查意见，请先处理。"
        if latest is None or not matches_latest:
            return "review", "草稿已保存，可以继续编辑。准备发布时再审查全文。"

        # Do not fill a missing role in this round with a result from an older one.
        batches = self.docs.store.select(
            Job,
            "project_id = ? AND kind = ?",
            (project.id, JobKind.REVIEW.value),
            order="created_at DESC, rowid DESC LIMIT 1",
        )
        if not batches or batches[0].input.get("version") != latest.number:
            return "review", "发布前需要完成全文审查。"
        batch = batches[0]
        if batch.status is not JobStatus.SUCCEEDED or set(
            batch.result.get("reviewers", [])
        ) != {r.value for r in PRD_REVIEWERS}:
            return "review", "本轮四方审查未全部完成，请重新审查全文。"
        scope = batch.input.get("scope")
        if scope and set(scope) != {s.code for s in sections}:
            return "review", "最近一轮仅审查了部分章节，请审查全文后发布。"
        return "publish", None

    def publish(self, project_id: str, version: int) -> Project:
        """Publish exactly the version the human selected, never an implicit latest.

        Repeating a valid publication is a no-op. A new latest snapshot must
        pass the same checks and be explicitly published; rollback is not implicit.
        """
        with self.docs.store.transaction():
            project = self.docs.project(project_id)
            state = self.state(
                project,
                self.docs.sections(project_id),
                self.docs.findings(project_id),
                self.docs.jobs.active_for(project_id),
            )
            if version != state.latest_version:
                raise Conflict(
                    "PUBLISH_VERSION_CHANGED", "当前稿已变更，请刷新后再发布。"
                )
            if state.publish_issue:
                raise Conflict("PUBLISH_NOT_READY", state.publish_issue)
            if project.published_version != version:
                project.published_version = version
                self.docs.touch(project)
        return project

    def export(self, project_id: str, version: int | None) -> tuple[str, str]:
        project = self.docs.project(project_id)
        if version is not None:
            snapshot = self.docs.version(project_id, version)
            if snapshot.frozen_markdown is not None:
                return snapshot.frozen_markdown, f"PRD-{project.code}-v{version}.md"
            label = f"v{version}-legacy"
        else:
            label = "draft"
        return self.docs.export_markdown(
            project_id, version
        ), f"PRD-{project.code}-{label}.md"
