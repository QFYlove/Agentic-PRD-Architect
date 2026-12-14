"""Delivery is a human action on a named snapshot, not a side effect of review."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from backend.main import create_app
from backend.tests.helpers import make_settings
from backend.v3.mock import MockGateway
from backend.v3.models import PRDVersion


@pytest.fixture
def app() -> Any:
    return create_app(
        settings=make_settings(enable_mock_llm=True, mock_delays_enabled=False)
    )


async def imported(client: AsyncClient, text: str) -> str:
    r = await client.post(
        "/api/v3/projects", json={"entry_mode": "review", "text": text, "name": "草案"}
    )
    assert r.status_code == 201, r.text
    project = r.json()["project"]
    assert project["published_version"] is None and project["stage"] != "deliver"
    return f"/api/v3/projects/{project['id']}"


async def check(app: Any, client: AsyncClient, url: str, **kwargs: Any) -> None:
    r = await client.post(f"{url}/reviews", json=kwargs)
    assert r.status_code == 202, r.text
    assert (await app.state.jobs.wait(r.json()["id"])).status == "succeeded"


async def publish(
    client: AsyncClient, url: str, version: int, ok: bool
) -> dict[str, Any]:
    r = await client.post(f"{url}/publish", json={"version": version})
    assert r.status_code == (200 if ok else 409), r.text
    return r.json()


async def test_publish_is_explicit_repeatable_and_bound_to_one_snapshot(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(client, "# 排班\n## 通知\n确认后发送邮件。")
    await publish(client, url, 1, False)  # import alone is not a review
    await check(app, client, url)
    summary = (await client.get(url)).json()
    assert summary["publish_issue"] is None and summary["stage"] != "deliver"
    assert summary["delivery_action"] == "publish"

    snapshot = await client.get(f"{url}/export.md?version=1")
    assert snapshot.headers["content-disposition"].endswith('-v1.md"')
    assert (await client.get(url)).json()["published_version"] is None
    first = await publish(client, url, 1, True)
    assert first["stage"] == "deliver" and first["published_version"] == 1
    assert first["working_matches_published"]
    assert (await publish(client, url, 1, True))["updated_at"] == first["updated_at"]

    section = (await client.get(f"{url}/sections")).json()["items"][0]
    edited = await client.patch(
        f"/api/v3/sections/{section['id']}",
        json={"row_version": section["row_version"], "body": "确认后发送短信。"},
    )
    assert edited.status_code == 200
    summary = (await client.get("/api/v3/projects")).json()["items"][0]
    assert summary["published_version"] == 1 and summary["stage"] != "deliver"
    assert not summary["working_matches_published"]
    draft = await client.get(f"{url}/export.md")
    assert draft.headers["content-disposition"].endswith('-draft.md"')
    assert "短信" in draft.text and "短信" not in snapshot.text
    await publish(client, url, 1, False)  # no implicit publication of the edit

    assert summary["delivery_action"] == "review"
    assert len((await client.get(f"{url}/versions")).json()["items"]) == 1
    await publish(client, url, 2, False)  # no review of the new version yet
    await check(app, client, url)
    await publish(client, url, 1, False)  # another tab still holding v1
    assert (await client.get(url)).json()["published_version"] == 1
    assert (await publish(client, url, 2, True))["published_version"] == 2
    assert (await client.get(f"{url}/export.md?version=1")).content == snapshot.content
    assert (await client.get(f"{url}/export.md?version=2")).content == draft.content
    assert len((await client.get(f"{url}/versions")).json()["items"]) == 2


async def test_frozen_bytes_survive_project_rename_and_new_internal_code(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(client, "# 工具\n## 通知\n试验引用（FR-01）。")
    await check(app, client, url)
    await publish(client, url, 1, True)
    frozen = (await client.get(f"{url}/export.md?version=1")).content
    assert b"FR-01" in frozen
    assert (await client.patch(url, json={"name": "已归档项目"})).status_code == 200
    added = await client.post(
        f"{url}/items", json={"group": "feature", "content": "增加短信通知。"}
    )
    assert added.status_code == 201 and added.json()["code"] == "FR-01", added.text
    assert b"FR-01" not in (await client.get(f"{url}/export.md")).content
    assert (await client.get(f"{url}/export.md?version=1")).content == frozen
    assert not (await client.get(url)).json()["working_matches_published"]
    # Even identical chapter text needs a new checkpoint if exported bytes changed.
    await check(app, client, url)
    assert (await publish(client, url, 2, True))["published_version"] == 2


async def test_accepted_blocker_and_pending_recheck_do_not_deliver(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(client, "## 验收\n核心流程可以完成。")
    await check(app, client, url)
    (finding,) = (await client.get(f"{url}/findings")).json()["items"]
    decided = await client.patch(
        f"/api/v3/findings/{finding['id']}", json={"status": "accepted"}
    )
    assert decided.status_code == 200
    state = (await client.get(url)).json()
    assert state["counts"]["open_findings"] == 0 and state["counts"]["blocking"] == 1
    assert state["stage"] != "deliver" and state["published_version"] is None
    assert state["delivery_action"] == "decide"
    await publish(client, url, 1, False)
    proposal = await client.post(f"{url}/optimize")
    assert (await app.state.jobs.wait(proposal.json()["id"])).status == "succeeded"
    (pending,) = (await client.get(f"{url}/proposals")).json()["items"]
    applied = await client.post(
        f"/api/v3/proposals/{pending['id']}/apply",
        json={"changes": [change["id"] for change in pending["changes"]]},
    )
    assert applied.status_code == 200, applied.text
    number = applied.json()["version"]
    assert number == 2
    assert "复查" in (await client.get(url)).json()["publish_issue"]
    await publish(client, url, number, False)


@pytest.mark.parametrize("fixed", [True, False])
async def test_saved_edit_to_a_blocker_needs_one_full_review_not_a_scoped_precheck(
    app: Any, client: AsyncClient, fixed: bool
) -> None:
    url = await imported(client, "## 验收\n核心流程可以完成。\n## 回执\n展示处理结果。")
    await check(app, client, url)
    (finding,) = (await client.get(f"{url}/findings")).json()["items"]
    assert finding["severity"] == "must_fix"
    section = (await client.get(f"{url}/sections")).json()["items"][0]
    body = "提交后展示订单号。" if fixed else "核心流程可以完成。另附说明。"
    saved = await client.patch(
        f"/api/v3/sections/{section['id']}",
        json={"row_version": section["row_version"], "body": body},
    )
    assert saved.is_success and saved.json()["impact"]["stale"] == [finding["code"]]
    assert body in (await client.get(f"{url}/export.md")).text
    state = (await client.get(url)).json()
    assert state["delivery_action"] == "review" and state["counts"]["blocking"] == 1
    await publish(client, url, 1, False)

    await check(app, client, url)
    state = (await client.get(url)).json()
    assert state["published_version"] is None
    assert state["delivery_action"] == ("publish" if fixed else "decide")
    await publish(client, url, 2, fixed)


async def test_incomplete_document_and_partial_review_batches_block_publication(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(
        client, "## 概述\n下单后发送通知。\n## 回复\n收件人可以直接答复。"
    )
    await check(app, client, url)
    sections = (await client.get(f"{url}/sections")).json()["items"]
    await check(app, client, url, sections=[sections[0]["code"]])
    await publish(client, url, 1, False)
    gateway = app.state.jobs.gateway
    assert isinstance(gateway, MockGateway)
    gateway.fail_tasks.add("review:biz")
    await check(app, client, url)
    await publish(client, url, 1, False)  # older business reviewer cannot stand in
    gateway.fail_tasks.clear()
    await check(app, client, url)
    await publish(client, url, 1, True)
    added = await client.post(f"{url}/sections", json={"title": "渠道偏好"})
    assert added.status_code == 201
    incomplete = await client.post(f"{url}/versions", json={"note": "大纲变更"})
    await publish(client, url, incomplete.json()["number"], False)
    assert (await client.get(url)).json()["stage"] == "prd"


async def test_active_review_and_accepted_nonblocker_need_a_human_decision(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(client, "## 重试\n任务长时间没有响应。")
    gateway = app.state.jobs.gateway
    assert isinstance(gateway, MockGateway)
    gateway.delay = 0.1
    job = (await client.post(f"{url}/reviews", json={})).json()
    assert "任务" in (await publish(client, url, 1, False))["error"]["message"]
    assert (await app.state.jobs.wait(job["id"])).status == "succeeded"
    issues = (await client.get(f"{url}/findings")).json()["items"]
    assert issues and all(f["severity"] != "must_fix" for f in issues)
    for f in issues:
        await client.patch(f"/api/v3/findings/{f['id']}", json={"status": "accepted"})
    denied = await publish(client, url, 1, False)
    assert "已采纳" in denied["error"]["message"]
    for f in issues:
        await client.patch(f"/api/v3/findings/{f['id']}", json={"status": "deferred"})
    assert (await publish(client, url, 1, True))["stage"] == "deliver"


async def test_reorder_alone_diverges_from_published_snapshot(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(
        client, "# 通知\n## 收件人\n所有关注者。\n## 发送时间\n每天 9 点。"
    )
    await check(app, client, url)
    await publish(client, url, 1, True)
    frozen = await client.get(f"{url}/export.md?version=1")
    sections = (await client.get(f"{url}/sections")).json()["items"]
    order = [{"code": s["code"], "level": s["level"]} for s in reversed(sections)]
    assert (await client.put(f"{url}/sections/order", json={"order": order})).is_success
    summary = (await client.get(url)).json()
    assert not summary["working_matches_published"] and summary["stage"] != "deliver"
    await publish(client, url, 1, False)
    assert (await client.get(f"{url}/export.md?version=1")).content == frozen.content


async def test_legacy_snapshot_can_be_read_but_not_published(
    app: Any, client: AsyncClient
) -> None:
    url = await imported(client, "## 回执\n保存已读时间。")
    # Simulate a version created before the migration; migration must not invent
    # historical title, redaction rules, or frozen bytes for these rows.
    store = app.state.project_store
    (snapshot,) = store.select(PRDVersion)
    snapshot.frozen_markdown = None
    store.update(snapshot)
    legacy = await client.get(f"{url}/export.md?version=1")
    assert "保存已读时间" in legacy.text
    assert legacy.headers["content-disposition"].endswith('-v1-legacy.md"')
    await publish(client, url, 1, False)
    assert (await client.get(url)).json()["delivery_action"] == "review"
    await check(app, client, url)
    await publish(client, url, 2, True)
    assert (await client.get(f"{url}/versions/1")).json()["frozen_markdown"] is None
