"""Section provenance is the frozen generator input, not today's requirements."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from backend.main import create_app
from backend.providers.mock import MockLLMProvider
from backend.tests.helpers import make_settings
from backend.tests.test_v3_workflow import create, items, sections, to_document
from backend.v3.document import Documents
from backend.v3.jobs import JobConflictError


@pytest.fixture
def app() -> Iterator[FastAPI]:
    app = create_app(
        settings=make_settings(enable_mock_llm=True, mock_delays_enabled=False),
        provider=MockLLMProvider(delays_enabled=False),
    )
    yield app
    app.state.project_store.close()


async def draft(client: AsyncClient, pid: str) -> dict[str, Any]:
    response = await client.post(f"/api/v3/projects/{pid}/briefs")
    response.raise_for_status()
    return dict(response.json())


async def confirm(client: AsyncClient, brief: dict[str, Any]) -> None:
    (await client.post(f"/api/v3/briefs/{brief['id']}/confirm")).raise_for_status()


async def sources(client: AsyncClient, section: dict[str, Any]) -> dict[str, Any]:
    response = await client.get(f"/api/v3/sections/{section['id']}/sources")
    response.raise_for_status()
    return dict(response.json())


async def test_changed_item_flags_only_linked_bodies_and_keeps_frozen_sources(
    app: FastAPI, client: AsyncClient
) -> None:
    pid = await to_document(app, client)
    item = next(i for i in await items(client, pid) if i["group"] == "feature")
    code = item["code"]
    original = await sections(client, pid)
    human = next(s for s in original if s["item_codes"] == [code])
    (
        await client.patch(
            f"/api/v3/sections/{human['id']}",
            json={"row_version": human["row_version"], "body": "需要保留的人工说明。"},
        )
    ).raise_for_status()
    before = await sections(client, pid)
    already_flagged = {s["id"] for s in before if s["needs_recheck"]}
    linked = {s["id"] for s in before if code in s["item_codes"]}
    assert linked and len(linked | already_flagged) < len(before)

    (
        await client.patch(
            f"/api/v3/items/{item['id']}",
            json={"content": "改成另一种功能", "status": "open"},
        )
    ).raise_for_status()
    new = await draft(client, pid)
    historical = await sources(client, human)
    assert (
        historical["source_brief_version"] == historical["current_brief_version"] == 1
    )
    assert historical["items"] == [
        {
            "code": code,
            "group": "功能需求",
            "content": item["content"],
            "status": "confirmed",
            "source_kind": "user",
            "source_round": item["source_round"],
            "source_quote": item["source_quote"],
        }
    ]
    assert item["source_quote"] and item["source_quote"] != "改成另一种功能"

    await confirm(client, new)
    after = await sections(client, pid)
    assert {s["id"] for s in after if s["needs_recheck"]} == linked | already_flagged
    assert [s | {"needs_recheck": False} for s in after] == [
        s | {"needs_recheck": False} for s in before
    ]
    assert next(s for s in after if s["id"] == human["id"])["origin"] == "human"
    assert await sources(client, human) == historical | {"current_brief_version": 2}

    # A reviewed change must not be re-raised on identical re-confirmations,
    # even though the section's recorded source version is still v1.
    docs = Documents(app.state.project_store, app.state.jobs)
    for section in docs.sections(pid):
        section.needs_recheck = False
        docs.store.update(section)
    await confirm(client, new)
    await confirm(client, await draft(client, pid))
    assert not any(s["needs_recheck"] for s in await sections(client, pid))

    (
        await client.patch(f"/api/v3/items/{item['id']}", json={"status": "rejected"})
    ).raise_for_status()
    await confirm(client, await draft(client, pid))
    assert {
        s["id"] for s in await sections(client, pid) if s["needs_recheck"]
    } == linked
    assert (await sources(client, human))["items"] == historical["items"]


async def test_handwritten_brief_only_marks_associated_sections(
    app: FastAPI, client: AsyncClient
) -> None:
    pid = await to_document(app, client)
    new = await draft(client, pid)
    section = next(s for s in new["sections"] if s["key"] == "position")
    codes = set(section["item_codes"])
    before = await sections(client, pid)
    related = {s["id"] for s in before if codes.intersection(s["item_codes"])}
    assert 0 < len(related) < len(before)
    (
        await client.patch(
            f"/api/v3/briefs/{new['id']}",
            json={"key": "position", "text": "限线下使用"},
        )
    ).raise_for_status()
    await confirm(client, new)
    assert {
        s["id"] for s in await sections(client, pid) if s["needs_recheck"]
    } == related

    # A new draft resets the manual passage to the assembled text. Reverting
    # a real edit is a change too, even if the new passage isn't marked edited.
    docs = Documents(app.state.project_store, app.state.jobs)
    for row in docs.sections(pid):
        row.needs_recheck = False
        docs.store.update(row)
    older_draft = await draft(client, pid)
    await confirm(client, await draft(client, pid))
    assert {
        s["id"] for s in await sections(client, pid) if s["needs_recheck"]
    } == related
    (
        await client.patch(
            f"/api/v3/briefs/{older_draft['id']}",
            json={"key": "features", "text": "过时的草案"},
        )
    ).raise_for_status()
    await confirm(client, older_draft)
    assert {
        s["id"] for s in await sections(client, pid) if s["needs_recheck"]
    } == related


async def test_plans_and_regenerated_bodies_record_the_brief_actually_used(
    app: FastAPI, client: AsyncClient
) -> None:
    pid = await create(app, client)
    first = await draft(client, pid)
    await confirm(client, first)
    docs = Documents(app.state.project_store, app.state.jobs)
    second = docs.draft_brief(pid)
    outline = docs.start_outline(pid)
    assert (await app.state.jobs.wait(outline.id)).status == "succeeded"
    planned = await sections(client, pid)
    assert planned and all(s["source_brief_version"] == 1 for s in planned)

    docs.confirm_brief(second.id)
    docs.confirm_outline(pid)
    third = docs.draft_brief(pid)
    job = docs.start_generation(pid, None)
    # No sleep: generation is queued with v2; v3 cannot slip past its writes.
    with pytest.raises(JobConflictError):
        docs.confirm_brief(third.id)
    assert docs.briefs(pid)[0].confirmed_at is None
    assert (await docs.jobs.wait(job.id)).status == "succeeded"
    rows = await sections(client, pid)
    assert all(s["source_brief_version"] == 2 for s in rows)
    snapshot = docs.version(pid, 1)
    assert all(s["source_brief_version"] == 2 for s in snapshot.sections)

    docs.confirm_brief(third.id)
    regenerated = docs.start_generation(pid, [rows[-1]["code"]])
    assert (await app.state.jobs.wait(regenerated.id)).status == "succeeded"
    versions = [s["source_brief_version"] for s in await sections(client, pid)]
    assert versions == [2] * (len(rows) - 1) + [3]
    assert docs.version(pid, 1) == snapshot


async def test_new_unlinked_constraint_flags_only_written_sections_with_a_brief(
    app: FastAPI, client: AsyncClient
) -> None:
    pid = await to_document(app, client)
    docs = Documents(app.state.project_store, app.state.jobs)
    written = {s.code for s in docs.sections(pid)}
    manual = docs.add_section(pid, title="补记", after=None, level=1)
    docs.save_section(
        manual.id, row_version=manual.row_version, body="手工记录。", title=None
    )
    docs.add_section(pid, title="待撰写", after=None, level=1)
    new = docs.draft_brief(pid)
    # A new rule in an otherwise empty Brief passage has no item-to-section
    # map. Each generated chapter saw that passage; neither extra chapter did.
    passage = next(s for s in new.sections if not s.item_codes)
    docs.edit_brief(new.id, passage.key, "不允许任何外部网络访问。")
    docs.confirm_brief(new.id)
    assert {s.code for s in docs.sections(pid) if s.needs_recheck} == written


async def test_legacy_provenance_is_not_inferred_from_current_items(
    app: FastAPI, client: AsyncClient
) -> None:
    pid = await to_document(app, client)
    docs = Documents(app.state.project_store, app.state.jobs)
    linked = next(s for s in docs.sections(pid) if s.item_codes)
    brief = docs.briefs(pid)[0]
    for item in brief.items:
        for key in ("source_kind", "source_quote", "source_round"):
            del item[key]
    docs.store.update(brief)  # Simulate pre-migration item snapshots.
    saved = docs.sources_of(linked.id)
    assert saved["source_brief_version"] == 1
    assert saved["items"] and all(
        all(i[k] is None for k in ("source_kind", "source_quote", "source_round"))
        for i in saved["items"]
    )
    docs.confirm_brief(docs.draft_brief(pid).id)
    assert not any(s.needs_recheck for s in docs.sections(pid))
    # A missing binding or a version that is only a draft is not evidence.
    for unknown in (None, docs.draft_brief(pid).version, 99):
        linked.source_brief_version = unknown
        docs.store.update(linked)
        result = docs.sources_of(linked.id)
        assert result["source_brief_version"] is None and result["items"] == []
        assert result["current_brief_version"] == 2


async def test_import_is_not_attributed_to_a_later_brief(
    app: FastAPI, client: AsyncClient
) -> None:
    response = await client.post(
        "/api/v3/projects",
        json={"text": "# 原文\n\n## 定位\n旧内容。", "entry_mode": "review"},
    )
    response.raise_for_status()
    pid = response.json()["project"]["id"]
    imported = (await sections(client, pid))[0]
    result = await sources(client, imported)
    assert result["source_brief_version"] is result["current_brief_version"] is None
    assert result["items"] == []
    (
        await client.post(
            f"/api/v3/projects/{pid}/items",
            json={"group": "position", "content": "线下工具", "priority": "P0"},
        )
    ).raise_for_status()
    await confirm(client, await draft(client, pid))
    second = await draft(client, pid)
    (
        await client.patch(
            f"/api/v3/briefs/{second['id']}",
            json={"key": "constraints", "text": "不得联网"},
        )
    ).raise_for_status()
    await confirm(client, second)
    assert await sources(client, imported) == result | {"current_brief_version": 2}
    assert (await sections(client, pid))[0] == imported
