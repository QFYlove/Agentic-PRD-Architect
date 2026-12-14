"""Targeted optimisation: proposals for accepted findings, applied by the user.

The Optimizer only ever sees findings the user accepted (or accepted with
changes). Its output is stored as a proposal and changes nothing; applying a
proposal is an ordinary user action that checks each section's row version, so
an edit made in the meantime is never overwritten.
"""

from __future__ import annotations

from typing import Any

from backend.v3.base import Base, Conflict, Invalid, NotFound
from backend.v3.document import Documents
from backend.v3.jobs import JobContext
from backend.v3.llm import OptimizerOutput
from backend.v3.models import (
    ChangeClass,
    ChangeState,
    ChangeType,
    Finding,
    FindingStatus,
    Job,
    JobKind,
    PRDSection,
    Proposal,
    ProposalChange,
    ProposalStatus,
    SectionOrigin,
    SectionStatus,
    now,
)
from backend.v3.prompts import OPTIMIZER_PROMPT
from backend.v3.rules import classify_change, compact, strip_internal_refs, summarize
from backend.v3.store import new_id

OPTIMIZABLE = (FindingStatus.ACCEPTED, FindingStatus.MODIFIED)


class Optimizer(Base):
    def __init__(self, store: Any, jobs: Any, documents: Documents) -> None:
        super().__init__(store, jobs)
        self.documents = documents

    def accepted_findings(self, project_id: str) -> list[Finding]:
        return [
            f
            for f in self.findings(project_id, "scope = 'prd'")
            if f.status in OPTIMIZABLE
        ]

    def start_optimize(self, project_id: str) -> Job:
        self.project(project_id)
        self.ensure_idle(project_id)
        findings = self.accepted_findings(project_id)
        if not findings:
            raise Invalid(
                "NOTHING_ACCEPTED", "Accept at least one finding before optimising."
            )
        sections = self.sections(project_id)
        numbers = {s.code: s.num for s in sections}
        allowed: dict[str, set[str]] = {}
        for f in findings:
            related = set(f.related_sections)
            nums = {numbers[code] for code in related if code in numbers}
            allowed[f.code] = {
                s.code
                for s in sections
                if s.code in related or set(s.depends) & nums or not f.section and not related
            }
        wanted: set[str] = set().union(*allowed.values())
        relevant = [s for s in sections if s.code in wanted]
        payload = {
            "findings": [
                {
                    "finding_code": f.code,
                    "title": f.title,
                    "problem": f.problem,
                    "recommendation": f.recommendation,
                    "user_note": f.user_note,
                    "sections": f.related_sections,
                    "evidence": f.evidence,
                }
                for f in findings
            ],
            "sections": [
                {
                    "code": s.code,
                    "num": s.num,
                    "title": s.title,
                    "body": s.body,
                    "human": s.origin is SectionOrigin.HUMAN,
                    "row_version": s.row_version,
                }
                for s in relevant
            ],
            "outline": [
                {"code": s.code, "num": s.num, "title": s.title} for s in sections
            ],
        }

        async def run(ctx: JobContext) -> dict[str, Any]:
            output = await ctx.structured(
                task="optimize",
                instructions=OPTIMIZER_PROMPT,
                payload=payload,
                schema=OptimizerOutput,
            )
            proposal = self.store_proposal(
                project_id, ctx.job.id, output, allowed, relevant
            )
            return {"proposal": proposal.code, "changes": len(proposal.changes)}

        return self.jobs.start(
            project_id=project_id,
            kind=JobKind.OPTIMIZE,
            input={
                "findings": sorted(allowed),
                "finding_revisions": {
                    f.code: f.updated_at.isoformat() for f in findings
                },
                "section_versions": {s.code: s.row_version for s in relevant},
            },
            runner=run,
        )

    def store_proposal(
        self,
        project_id: str,
        job_id: str,
        output: OptimizerOutput,
        allowed: dict[str, set[str]],
        snapshot: list[PRDSection],
    ) -> Proposal:
        """Resolve targets only against the full-text sections sent to the model.

        Outline-only entries are navigation context, not permission to write. A
        section number is interpreted as it was at dispatch, never at completion.
        """
        targets = {ref: s for s in snapshot for ref in (s.code, s.num)}
        proposal = Proposal(
            id=new_id(),
            project_id=project_id,
            code=self.store.next_code(project_id, "PR"),
            job_id=job_id,
            status=ProposalStatus.PENDING,
            objective=output.objective.strip(),
            declined=[
                {"finding_code": d.finding_code, "reason": d.reason}
                for d in output.declined
                if d.finding_code in allowed
            ],
            created_at=now(),
        )
        changes: list[ProposalChange] = []
        internal = self.internal_codes(project_id)
        for position, raw in enumerate(output.changes):
            codes = list(dict.fromkeys(raw.finding_codes))
            section = targets.get(raw.section.strip())
            if section is None or not codes or any(
                code not in allowed or section.code not in allowed[code] for code in codes
            ):
                continue
            if any(ref.strip() not in targets for ref in raw.affected_sections):
                continue
            new_title = None
            if raw.change_type is ChangeType.ADD:
                new_title = strip_internal_refs(raw.new_title or "", internal).strip()
                if not new_title:
                    continue
            before = "" if raw.change_type is ChangeType.ADD else section.body
            if raw.change_type is ChangeType.REMOVE:
                after = ""
            elif raw.change_type is ChangeType.RETAIN:
                after = section.body
            else:
                after = strip_internal_refs(raw.after, internal).strip()
                if not after:
                    continue
            warnings = [
                phrase
                for phrase in raw.must_preserve
                if raw.change_type is not ChangeType.REMOVE
                and compact(phrase) not in compact(after)
            ]
            changes.append(
                ProposalChange(
                    id=new_id(),
                    proposal_id=proposal.id,
                    position=position,
                    change_type=raw.change_type,
                    section_code=section.code,
                    new_title=new_title,
                    reason=raw.reason.strip(),
                    before=before,
                    after=after,
                    finding_codes=codes,
                    affected_sections=[
                        targets[ref.strip()].code for ref in raw.affected_sections
                    ],
                    must_preserve=raw.must_preserve,
                    human_section=section.origin is SectionOrigin.HUMAN,
                    base_row_version=section.row_version,
                    warnings=warnings,
                    state=(
                        ChangeState.SKIPPED
                        if raw.change_type is ChangeType.RETAIN
                        else ChangeState.PENDING
                    ),
                )
            )
        proposal.changes = changes
        with self.store.transaction():
            self.store.insert(proposal)
            for change in changes:
                self.store.insert(change)
        return proposal

    # --- proposals --------------------------------------------------------------

    def proposal(self, proposal_id: str) -> Proposal:
        proposal = self.store.get(Proposal, proposal_id)
        if proposal is None:
            raise NotFound("proposal")
        self.project(proposal.project_id)
        proposal.changes = self.store.select(
            ProposalChange, "proposal_id = ?", (proposal.id,), order="position"
        )
        return proposal

    def proposals(self, project_id: str) -> list[Proposal]:
        self.project(project_id)
        rows = self.store.select(
            Proposal, "project_id = ?", (project_id,), order="created_at DESC"
        )
        return [self.proposal(p.id) for p in rows]

    def _locked_proposal(self, proposal_id: str) -> Proposal:
        # sqlite starts the transaction on the first DML, not on SELECT. Take the
        # writer lock *before* checking decisions, section anchors or change states.
        self.store.rows(
            "UPDATE v3_proposals SET status = status WHERE id = ?", (proposal_id,)
        )
        return self.proposal(proposal_id)

    def discard(self, proposal_id: str) -> Proposal:
        with self.store.transaction():
            proposal = self._locked_proposal(proposal_id)
            if proposal.status is ProposalStatus.DISCARDED:
                return proposal
            if proposal.status is ProposalStatus.APPLIED:
                raise Conflict("PROPOSAL_CLOSED", "This proposal was already applied.")
            for change in proposal.changes:
                if change.state is ChangeState.PENDING:
                    change.state = ChangeState.SKIPPED
                    self.store.update(change)
            proposal.status = ProposalStatus.DISCARDED
            self.store.update(proposal)
            return proposal

    def _write_change(
        self, section: PRDSection, change: ProposalChange
    ) -> tuple[bool, ChangeClass | None]:
        """Called under the writer lock; ADD's anchor guard also covers insertion."""
        if change.change_type is ChangeType.REMOVE:
            # Do not delete the last written section: no version could record it.
            removed = self.store.rows(
                "DELETE FROM v3_sections WHERE id = ? AND row_version = ? "
                "AND EXISTS (SELECT 1 FROM v3_sections WHERE project_id = ? "
                "AND id != ? AND body != '') RETURNING id",
                (section.id, change.base_row_version, section.project_id, section.id),
            )
            if removed:
                self.documents._renumber(self.sections(section.project_id))
            return bool(removed), None
        if change.change_type is ChangeType.ADD:
            if not change.new_title:
                return False, None
            added = self.documents.add_section(
                section.project_id,
                title=change.new_title,
                after=section.code,
                level=section.level,
            )
            added.body = change.after
            added.summary = summarize(change.after)
            added.origin = SectionOrigin.OPTIMIZED
            added.status = SectionStatus.DONE
            added.needs_recheck = True
            added.row_version += 1
            self.store.update(added)
            return True, None
        if change.change_type not in (ChangeType.UPDATE, ChangeType.CONSOLIDATE):
            return False, None
        kind = classify_change(section.title, section.body, change.after)
        section.body = change.after
        section.summary = summarize(change.after)
        if section.origin is not SectionOrigin.HUMAN:
            section.origin = SectionOrigin.OPTIMIZED
        section.needs_recheck = True
        section.status = SectionStatus.DONE
        section.error = None
        section.row_version += 1
        section.updated_at = now()
        return self.store.update_section_if_current(
            section, change.base_row_version
        ), kind

    def apply(self, proposal_id: str, change_ids: list[str] | None) -> dict[str, Any]:
        if not change_ids:
            raise Invalid("NOTHING_CHOSEN", "Choose at least one change to apply.")
        selected = set(change_ids)
        applied: list[ProposalChange] = []
        conflicts: list[str] = []
        touched: list[tuple[PRDSection, ChangeClass]] = []
        impact: dict[str, list[str]] = {"sections": [], "stale": []}
        version = None
        with self.store.transaction():
            proposal = self._locked_proposal(proposal_id)
            if not selected.issubset(c.id for c in proposal.changes):
                raise Invalid("UNKNOWN_CHANGE", "Only select changes in this proposal.")
            if proposal.status is ProposalStatus.DISCARDED:
                raise Conflict("PROPOSAL_CLOSED", "This proposal was discarded.")
            project_id = proposal.project_id
            job = self.store.get(Job, proposal.job_id)
            # Old proposals predate pinned inputs: keep their diff but fail closed.
            inputs = job.input if job and job.project_id == project_id else {}
            revisions = inputs.get("finding_revisions", {})
            bases = inputs.get("section_versions", {})
            accepted = {
                f.code: f
                for f in self.accepted_findings(project_id)
                if revisions.get(f.code) == f.updated_at.isoformat()
            }
            for change in proposal.changes:
                if change.id not in selected or change.state is not ChangeState.PENDING:
                    continue
                section = self.section_by_code(project_id, change.section_code)
                if (
                    not change.finding_codes
                    or any(code not in accepted for code in change.finding_codes)
                    or section is None
                    or section.row_version != change.base_row_version
                    or section.status is SectionStatus.GENERATING
                    or bases.get(section.code) != change.base_row_version
                    or change.human_section != (section.origin is SectionOrigin.HUMAN)
                ):
                    conflicts.append(change.id)
                    continue
                written, kind = self._write_change(section, change)
                if not written:
                    conflicts.append(change.id)
                    continue
                if kind is not None:
                    touched.append((section, kind))
                change.state = ChangeState.APPLIED
                self.store.update(change)
                applied.append(change)

            addressed = {code for c in applied for code in c.finding_codes}
            pending_codes = {
                code
                for c in proposal.changes
                if c.state is ChangeState.PENDING
                for code in c.finding_codes
            }
            fixed = sorted(addressed - pending_codes)
            if applied:
                for code in fixed:
                    self.set_finding_status(
                        accepted[code],
                        FindingStatus.RESOLVED,
                        actor="user",
                        note=f"已应用修改提案 {proposal.code}，等待复查确认",
                    )
                for section, kind in touched:
                    result = self.documents.impact_of(
                        section, kind, preserve_findings=addressed & pending_codes
                    )
                    impact["sections"] += result["sections"]
                    impact["stale"] += result["stale"]
                proposal.status = (
                    ProposalStatus.PARTIAL if pending_codes else ProposalStatus.APPLIED
                )
                self.store.update(proposal)
                version = self.documents.create_version(
                    project_id,
                    source="ai_optimize",
                    actor="AI 优化（你确认）",
                    note=f"按 {proposal.code} 修改：{proposal.objective}"[:200],
                    finding_codes=sorted(addressed),
                ).number
        return {
            "applied": [c.id for c in applied],
            "conflicts": conflicts,
            "findings": fixed,
            "impact": impact,
            "version": version,
        }
