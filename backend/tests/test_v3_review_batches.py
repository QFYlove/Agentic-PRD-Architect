"""PA-016: a report describes one actual review job, including absent roles."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient

from backend.main import create_app
from backend.tests.helpers import make_settings
from backend.tests.test_v3_workflow import findings, gateway, review, sections, wait_job
from backend.v3.models import Reviewer
from backend.v3.rubric import RUBRICS

ROLES = ["product", "ux", "tech", "biz"]
DOCUMENT = (
    "# 任务管理\n\n## 概述\n用户可以添加任务。\n\n## 验收标准\n核心流程可以完成。"
)


@pytest.fixture
def app() -> Iterator[Any]:
    application = create_app(
        settings=make_settings(enable_mock_llm=True, mock_delays_enabled=False)
    )
    yield application
    application.state.project_store.close()


async def import_document(client: AsyncClient) -> str:
    response = await client.post(
        "/api/v3/projects", json={"entry_mode": "review", "text": DOCUMENT}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["project"]["id"])


async def test_partial_round_has_its_own_version_scope_and_scores(
    app: Any, client: AsyncClient
) -> None:
    project = await import_document(client)
    url = f"/api/v3/projects/{project}/reviews"
    assert (await client.get(url)).json() == {"batch": None, "items": []}
    for value, role in enumerate(ROLES, 1):
        gateway(app).responses[f"review:{role}"] = {
            "reviewer": role,
            "summary": role,
            "dimension_scores": [
                {"dimension": d.id, "score": value, "rationale": "独立审查"}
                for d in RUBRICS[Reviewer(role)]
            ],
        }
    first = await review(app, client, project)
    full = (await client.get(url)).json()
    assert full["batch"]["scope"] == full["batch"]["missing_reviewers"] == []
    assert full["batch"]["version_number"] == 1
    assert [r["score"] for r in full["items"]] == [20, 40, 60, 80]

    # A pure reorder changes which text e.g. section 1 denotes, even if the
    # titles and bodies haven't changed. The job must point to the new order.
    target, other = await sections(client, project)
    reordered = await client.put(
        f"/api/v3/projects/{project}/sections/order",
        json={"order": [{"code": s["code"], "level": 1} for s in (other, target)]},
    )
    assert reordered.status_code == 200
    gateway(app).fail_tasks = {"review:biz"}
    code = target["code"]
    second = await wait_job(
        app, (await client.post(url, json={"sections": [code, code]})).json()
    )
    latest = (await client.get(url)).json()
    batch = latest["batch"]
    assert (batch["job_id"], batch["version_number"], batch["scope"]) == (
        second["id"],
        2,
        [code],
    )
    assert batch["scope_sections"] == [{"code": code, "num": "2", "title": "概述"}]
    assert batch["missing_reviewers"] == ["biz"]
    assert [(r["reviewer"], r["score"]) for r in latest["items"]] == list(
        zip(ROLES[:3], [20, 40, 60], strict=True)
    )
    assert all(
        r["job_id"] == second["id"]
        and r["version_number"] == 2
        and r["scope"] == [code]
        for r in latest["items"]
    )
    assert batch["previous_job_id"] == first["id"]
    assert (await client.get(url, params={"job_id": first["id"]})).json() == full

    # Even after deleting the target, previous reports retain the reviewed label.
    target = next(s for s in await sections(client, project) if s["code"] == code)
    removed = await client.delete(
        f"/api/v3/sections/{target['id']}",
        params={"row_version": target["row_version"]},
    )
    assert removed.status_code == 204
    assert (await client.get(url, params={"job_id": second["id"]})).json() == latest
    other_project = await import_document(client)
    foreign = await client.get(
        f"/api/v3/projects/{other_project}/reviews", params={"job_id": first["id"]}
    )
    assert foreign.status_code == 404


async def test_running_and_all_failed_rounds_never_inherit_earlier_results(
    app: Any, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await import_document(client)
    url = f"/api/v3/projects/{project}/reviews"
    first = await review(app, client, project)
    assert first["status"] == "succeeded"
    gate = asyncio.Event()
    monkeypatch.setattr(gateway(app), "_wait", gate.wait)
    gateway(app).fail_tasks = {f"review:{r}" for r in ROLES}
    target = (await sections(client, project))[0]["code"]
    job = (await client.post(url, json={"sections": [target]})).json()
    pending = (await client.get(url)).json()
    assert pending["batch"]["job_id"] == job["id"]
    assert pending["batch"]["status"] in {"running", "queued"}
    assert pending["items"] == []
    gate.set()
    assert (await wait_job(app, job))["status"] == "failed"
    current = (await client.get(url)).json()
    assert current["items"] == []
    batch = current["batch"]
    assert batch["job_id"] == job["id"] and batch["status"] == "failed"
    assert batch["scope"] == [target] and batch["version_number"] == 1
    assert batch["missing_reviewers"] == ROLES
    assert batch["previous_job_id"] == first["id"]
    previous = (
        await client.get(url, params={"job_id": batch["previous_job_id"]})
    ).json()
    assert {r["job_id"] for r in previous["items"]} == {first["id"]}
    assert [r["reviewer"] for r in previous["items"]] == ROLES


async def test_scoped_review_only_reads_and_mutates_selected_sections(
    app: Any, client: AsyncClient
) -> None:
    project = await import_document(client)
    url = f"/api/v3/projects/{project}/reviews"
    target, other = await sections(client, project)
    assert (await review(app, client, project))["status"] == "succeeded"
    [earlier] = await findings(client, project)
    assert earlier["related_sections"] == [other["code"]]
    observed = []

    def stray_output(payload: dict[str, Any]) -> dict[str, Any]:
        observed.append(payload)
        # Even if a model invents an out-of-scope finding and a resolution,
        # neither may be persisted against the other section.
        return {
            "reviewer": "product",
            "summary": "已复查",
            "dimension_scores": [],
            "findings": [
                {
                    "title": "范围外的意见",
                    "severity": "must_fix",
                    "category": "requirement_gap",
                    "section": other["num"],
                    "evidence": "核心流程可以完成",
                    "problem": "无法验收",
                    "recommendation": "修改",
                }
            ],
            "resolutions": [{"finding_code": earlier["code"], "status": "resolved"}],
        }

    gateway(app).responses["review:product"] = stray_output
    result = await wait_job(
        app, (await client.post(url, json={"sections": [target["code"]]})).json()
    )
    assert result["status"] == "succeeded"
    [payload] = observed
    assert payload["previous_findings"] == []
    assert [s["code"] for s in payload["sections"]] == [target["code"]]
    assert await findings(client, project) == [earlier]
    product = (await client.get(url)).json()["items"][0]
    assert product["filtered_findings"] == 1 and not product["blocking"]
    assert product["score"] is None and product["finding_codes"] == []


async def test_merged_severity_does_not_leak_between_role_verdicts(
    app: Any, client: AsyncClient
) -> None:
    project = await import_document(client)
    target = (await sections(client, project))[0]
    for role, severity in (("product", "should_fix"), ("biz", "must_fix")):
        gateway(app).responses[f"review:{role}"] = {
            "reviewer": role,
            "summary": "已审查",
            "dimension_scores": [],
            "findings": [
                {
                    "title": "任务范围不明确",
                    "category": "scope_priority",
                    "severity": severity,
                    "section": target["num"],
                    "evidence": "用户可以添加任务",
                    "problem": "没有优先级",
                    "recommendation": "说明优先级",
                }
            ],
        }
    assert (await review(app, client, project))["status"] == "succeeded"
    report = (await client.get(f"/api/v3/projects/{project}/reviews")).json()
    roles = {r["reviewer"]: r for r in report["items"]}
    assert roles["product"]["finding_codes"] == roles["biz"]["finding_codes"]
    assert roles["product"]["blocking"] is False and roles["biz"]["blocking"] is True
    [merged] = await findings(client, project)
    assert (
        merged["severity"] == "must_fix"
        and merged["code"] in roles["product"]["finding_codes"]
    )


async def test_invalid_target_never_widens_or_creates_a_round(
    app: Any, client: AsyncClient
) -> None:
    project = await import_document(client)
    base = f"/api/v3/projects/{project}"
    target = (await sections(client, project))[0]["code"]
    added = (await client.post(f"{base}/sections", json={"title": "空白章节"})).json()
    for scope in ([], ["unknown"], [target, "unknown"], [added["code"]]):
        refused = await client.post(f"{base}/reviews", json={"sections": scope})
        assert (
            refused.status_code == 422
            and refused.json()["error"]["code"] == "INVALID_REVIEW_SCOPE"
        )
    assert (await client.get(f"{base}/reviews")).json()["batch"] is None
    assert gateway(app).calls == []
