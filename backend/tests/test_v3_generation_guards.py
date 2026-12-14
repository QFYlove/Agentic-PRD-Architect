"""Deterministic generation races: real jobs/store, a gated mock stream, no sleeps."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from backend.prd_document import PRD_COMPLETION_MARKER
from backend.providers.base import ProviderTextEvent
from backend.schemas import TokenUsage
from backend.tests.helpers import make_settings
from backend.v3.base import Conflict, Invalid
from backend.v3.document import Documents
from backend.v3.jobs import JobManager
from backend.v3.mock import MockGateway
from backend.v3.models import (
    Brief,
    Depth,
    EntryMode,
    JobStatus,
    PRDSection,
    Project,
    SectionOrigin,
    SectionStatus,
    now,
)
from backend.v3.store import ProjectStore


class GatedGateway(MockGateway):
    def __init__(self, *, fail: bool = False, resist_cancel: bool = False) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelling = asyncio.Event()
        self.payloads: list[dict[str, Any]] = []
        self.fail = fail
        self.resist_cancel = resist_cancel

    async def stream(self, **kwargs: Any) -> AsyncIterator[ProviderTextEvent]:
        self.payloads.append(kwargs["payload"])
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            if not self.resist_cancel:
                raise
            self.cancelling.set()
            await self.release.wait()
        if self.fail:
            yield ProviderTextEvent(model=self.model, finish_reason="length")
        else:
            yield ProviderTextEvent(
                model=self.model,
                delta=f"Generated candidate.\n\n{PRD_COMPLETION_MARKER}",
                finish_reason="stop",
                usage=TokenUsage(),
            )


def workspace(gateway: GatedGateway, *, count: int = 1) -> Documents:
    store = ProjectStore(":memory:")
    settings = make_settings(enable_mock_llm=True, database_path=":memory:")
    docs = Documents(store, JobManager(store=store, gateway=gateway, settings=settings))
    store.insert(
        Project(
            id="p",
            code="P-01",
            name="Test",
            entry_mode=EntryMode.IDEA,
            depth=Depth.BRIEF,
            language="zh",
            round=1,
            outline_confirmed_at=now(),
            created_at=now(),
            updated_at=now(),
        )
    )
    store.insert(
        Brief(
            id="b",
            project_id="p",
            version=4,
            sections=[],
            created_at=now(),
            confirmed_at=now(),
        )
    )
    for i in range(1, count + 1):
        store.insert(
            PRDSection(
                id=str(i),
                project_id="p",
                code=f"S-{i:02}",
                position=i,
                level=1,
                num=str(i),
                title=f"Chapter {i}",
                origin=SectionOrigin.AI,
                status=SectionStatus.PLANNED,
                row_version=2,
                updated_at=now(),
            )
        )
    return docs


@pytest.mark.parametrize("fail", [False, True])
async def test_stale_output_or_error_does_not_overwrite_either_human_edit(
    fail: bool,
) -> None:
    gateway = GatedGateway(fail=fail)
    docs = workspace(gateway, count=2)
    job = docs.start_generation("p", None)
    await asyncio.wait_for(gateway.started.wait(), timeout=2)
    assert docs.owned_section("1").generation_job_id == job.id
    for section in docs.sections("p"):
        docs.save_section(section.id, row_version=2, body="Human revision.", title=None)
    gateway.release.set()
    result = await docs.jobs.wait(job.id)
    assert result.status == JobStatus.SUCCEEDED
    assert result.result["done"] == result.result["failed"] == []
    assert result.result["skipped"] == ["S-01", "S-02"]
    assert result.result["version"] is None
    conflicts = result.result.get("conflicts", [])
    if fail:
        assert not conflicts  # no completed candidate to show
    else:
        assert conflicts == [
            {
                "code": "S-01",
                "title": "Chapter 1",
                "base_row_version": 2,
                "current_row_version": 3,
                "source_brief_version": 4,
                "before": "Human revision.",
                "after": "Generated candidate.",
            }
        ]
    assert len(gateway.payloads) == 1  # edited queued chapter was never sent
    assert gateway.payloads[0]["section"]["row_version"] == 2
    for section in docs.sections("p"):
        assert (section.body, section.row_version, section.origin) == (
            "Human revision.",
            3,
            SectionOrigin.HUMAN,
        )
        assert section.status == SectionStatus.DONE
        assert section.error is section.generation_job_id is None
        assert section.source_brief_version is None


async def test_cancel_releases_inflight_chapter_and_default_retry_skips_done() -> None:
    gateway = GatedGateway()
    docs = workspace(gateway, count=3)
    gateway.release.set()
    first = docs.start_generation("p", ["S-01"])
    assert (await docs.jobs.wait(first.id)).result["done"] == ["S-01"]
    completed = docs.owned_section("1")
    assert (
        completed.source_brief_version == gateway.payloads[0]["brief"]["version"] == 4
    )
    gateway.started.clear()
    gateway.release.clear()
    interrupted = docs.start_generation("p", None)
    await asyncio.wait_for(gateway.started.wait(), timeout=2)
    assert (await docs.jobs.cancel(interrupted.id)).status == JobStatus.CANCELLED
    retryable = docs.owned_section("2")
    assert retryable.status == SectionStatus.FAILED and retryable.error
    assert retryable.generation_job_id is None and retryable.row_version == 2
    assert docs.owned_section("3").status == SectionStatus.PLANNED
    gateway.release.set()
    retry = docs.start_generation("p", None)
    assert (await docs.jobs.wait(retry.id)).result["done"] == ["S-02", "S-03"]
    assert docs.owned_section("1") == completed
    assert [p["section"]["num"] for p in gateway.payloads] == ["1", "2", "2", "3"]
    with pytest.raises(Invalid, match="Every section"):
        docs.start_generation("p", None)


async def test_cancel_before_runner_starts_emits_one_terminal_event() -> None:
    gateway = GatedGateway()
    docs = workspace(gateway)
    queued = docs.start_generation("p", None)
    assert (await docs.jobs.cancel(queued.id)).status == JobStatus.CANCELLED
    assert not gateway.payloads and docs.jobs.active_for("p") is None
    assert [e.event for e in docs.store.job_events(queued.id)] == ["job_cancelled"]
    assert docs.owned_section("1").status == SectionStatus.PLANNED


@pytest.mark.parametrize("restart", [True, False])
async def test_late_runner_cannot_replace_successor_at_identical_revision(
    restart: bool,
) -> None:
    old_gateway, new_gateway = GatedGateway(resist_cancel=True), GatedGateway()
    docs = workspace(old_gateway)
    old = docs.start_generation("p", None)
    await asyncio.wait_for(old_gateway.started.wait(), timeout=2)
    replacement = JobManager(
        store=docs.store, gateway=new_gateway, settings=docs.jobs.settings
    )
    restarted = Documents(docs.store, replacement)
    cancel = None
    if restart:
        assert replacement.recover_interrupted() == [old.id]
    else:
        cancel = asyncio.create_task(docs.jobs.cancel(old.id))
        await asyncio.wait_for(old_gateway.cancelling.wait(), timeout=2)
    assert docs.owned_section("1").status == SectionStatus.FAILED
    assert docs.owned_section("1").generation_job_id is None
    retry = restarted.start_generation("p", None)
    await asyncio.wait_for(new_gateway.started.wait(), timeout=2)
    owner = docs.owned_section("1")
    assert owner.row_version == 2 and owner.generation_job_id == retry.id
    old_gateway.release.set()  # simulate a provider completing after recovery
    terminal = await cancel if cancel is not None else await docs.jobs.wait(old.id)
    if restart:
        assert terminal.status == JobStatus.FAILED
        assert terminal.error and terminal.error.retryable
    else:
        assert terminal.status == JobStatus.CANCELLED
    assert terminal.result["conflicts"][0]["after"] == "Generated candidate."
    assert docs.owned_section("1") == owner and not docs.versions("p")
    assert [e.event for e in docs.store.job_events(old.id)] == [
        "job_started",
        "section_started",
        "job_failed" if restart else "job_cancelled",
    ]
    new_gateway.release.set()
    assert (await replacement.wait(retry.id)).result["done"] == ["S-01"]
    assert docs.owned_section("1").row_version == 3
    assert len(docs.versions("p")) == 1


async def test_startup_recovers_legacy_orphans_but_keeps_human_content() -> None:
    gateway = GatedGateway()
    docs = workspace(gateway, count=2)
    for section in docs.sections("p"):
        section.status = SectionStatus.GENERATING
        if section.id == "2":
            section.origin, section.body = SectionOrigin.HUMAN, "My draft."
        docs.store.update(section)
    assert docs.jobs.recover_interrupted() == []
    assert docs.owned_section("1").status == SectionStatus.FAILED
    assert docs.owned_section("2").status == SectionStatus.DONE
    gateway.release.set()
    retry = docs.start_generation("p", None)
    assert (await docs.jobs.wait(retry.id)).result["done"] == ["S-01"]
    assert docs.owned_section("2").body == "My draft."
    with pytest.raises(Conflict):
        docs.start_generation("p", ["S-02"])
