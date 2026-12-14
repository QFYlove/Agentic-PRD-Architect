"""PA-013/020: evidence must come from the input being cited."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from backend.main import create_app
from backend.providers.mock import MockLLMProvider
from backend.tests.helpers import make_settings
from backend.tests.test_v3_workflow import create, gateway, items, wait_job
from backend.v3.models import Message, now
from backend.v3.store import new_id


@pytest.fixture
def app() -> Any:
    return create_app(
        settings=make_settings(enable_mock_llm=True, database_path=":memory:"),
        provider=MockLLMProvider(delays_enabled=False),
    )


async def test_brief_checks_selected_text_not_item_ids(
    app: Any, client: AsyncClient
) -> None:
    pid = await create(app, client)
    path = f"/api/v3/projects/{pid}"
    first = (await client.post(f"{path}/briefs")).json()
    key = "solution"
    text = "交付限制：仅在本地交付。\n禁止上传原始数据。"
    assert (
        await client.patch(
            f"/api/v3/briefs/{first['id']}", json={"key": key, "text": text}
        )
    ).is_success
    await client.post(f"/api/v3/briefs/{first['id']}/confirm")
    second = (await client.post(f"{path}/briefs")).json()
    await client.patch(
        f"/api/v3/briefs/{second['id']}", json={"key": key, "text": "允许云端交付。"}
    )
    code = first["items"][0]["code"]

    def finding(title: str, section: str, quote: str) -> dict[str, Any]:
        return {
            "title": title,
            "kind": "risk",
            "severity": "should_fix",
            "problem": title,
            "evidence": "模型写的解释不自动成为证据",
            "recommendation": "检查约束。",
            "evidence_items": [code],
            "brief_citations": [{"section_key": section, "quote": quote}],
        }

    seen = []

    def analyze(payload: dict[str, Any]) -> dict[str, Any]:
        seen.append(payload)
        valid = finding("本地交付验收", key, "仅在本地交付。")
        return {
            "summary": "不应作为已核实的结论",
            "findings": [
                valid,
                {**valid, "title": "只有条目没有引文", "brief_citations": []},
                finding("新版本原话", key, "允许云端交付。"),
                finding("原文在别的段落", "goals", "禁止上传原始数据。"),
                {
                    **valid,
                    "brief_citations": valid["brief_citations"]
                    + [{"section_key": key, "quote": "凭空杜撰"}],
                },
            ],
        }

    gateway(app).responses["analyze"] = analyze
    job = (await client.post(f"{path}/analyze", json={"brief_id": first["id"]})).json()
    done = await wait_job(app, job)
    assert done["status"] == "succeeded"
    assert done["result"]["without_evidence"] == 4
    snapshot = seen[0]["brief"]
    assert snapshot["version"] == 1
    assert next(s for s in snapshot["sections"] if s["key"] == key) == {
        "key": key,
        "title": "解决方案概述",
        "text": text,
        "edited": True,
        "item_codes": [],
    }
    [stored] = (
        await client.get(f"{path}/findings", params={"scope": "baseline"})
    ).json()["items"]
    assert stored["brief_version"] == 1 and stored["evidence_verified"]
    assert stored["evidence"] == "解决方案概述：「仅在本地交付。」"
    assert stored["related_items"] == []  # Unrelated real code is not evidence.
    assert (
        "4 项依据不足"
        in (await client.get(f"{path}/conversation")).json()["messages"][-1]["content"]
    )


async def test_mock_rechecks_edited_body_and_rebinds_existing_evidence(
    app: Any, client: AsyncClient
) -> None:
    pid = await create(app, client)
    path = f"/api/v3/projects/{pid}"
    await wait_job(app, (await client.post(f"{path}/analyze")).json())
    existing = (
        await client.get(f"{path}/findings", params={"scope": "baseline"})
    ).json()["items"]
    conflict = next(f for f in existing if f["kind"] == "conflict")
    await client.patch(
        f"/api/v3/findings/{conflict['id']}", json={"status": "deferred"}
    )
    brief = (await client.post(f"{path}/briefs")).json()
    for key, text in [
        ("goals", "首次操作在五分钟内完成。"),
        ("constraints", "交付限额为两人日。"),
    ]:
        await client.patch(
            f"/api/v3/briefs/{brief['id']}", json={"key": key, "text": text}
        )
    await wait_job(
        app,
        (await client.post(f"{path}/analyze", json={"brief_id": brief["id"]})).json(),
    )
    checked = [
        f
        for f in (
            await client.get(f"{path}/findings", params={"scope": "baseline"})
        ).json()["items"]
        if f["brief_version"] == 1
    ]
    assert not any(f["kind"] == "gap" for f in checked)
    found = next(f for f in checked if f["kind"] == "conflict")
    assert found["id"] == conflict["id"] and found["status"] == "deferred"
    assert "产品约束：「交付限额为两人日。」" in found["evidence"]
    assert "核心功能范围：「" in found["evidence"]


def extracted(group: str, content: str, quote: str) -> dict[str, str]:
    return {
        "group": group,
        "content": content,
        "status": "proposed",
        "source_kind": "user",
        "source_quote": quote,
    }


@pytest.mark.parametrize("legacy", [False, True])
async def test_questions_never_become_user_evidence_and_negation_is_preserved(
    app: Any, client: AsyncClient, legacy: bool
) -> None:
    pid = await create(app, client, "为团队整理文档。")
    path = f"/api/v3/projects/{pid}"
    question = next(
        q
        for q in (await client.get(f"{path}/conversation")).json()["questions"]
        if q["state"] == "pending"
    )
    answer = "没有这个要求。不要统计在线时长。"
    extra = "允许本地归档。\n只需要 PDF 格式。"
    seen = []

    def explore(payload: dict[str, Any]) -> dict[str, Any]:
        seen.extend(
            m["content"] for m in payload["recent_rounds"] if m["role"] == "user"
        )
        return {
            "understanding": "记下了。",
            "items": [
                extracted("feature", "必须分析用户画像", question["text"]),
                extracted("user", "特定用户", "没有这个要求。"),
                extracted("decision", "统计在线时长", "统计在线时长"),
                extracted("constraint", "不要统计在线时长。", "不要统计在线时长。"),
                extracted("solution", "允许本地归档。", "允许本地归档。"),
                extracted("alternative", "PDF格式", "PDF格式"),
                extracted("scenario", "仅限本地", f"{answer}\n{extra}"),
            ],
        }

    gateway(app).responses["explore"] = explore
    if legacy:
        app.state.project_store.insert(
            Message(
                id=new_id(),
                project_id=pid,
                round=2,
                role="user",
                kind="answer",
                content=f"{question['text']}\n{answer}\n{extra}",
                answers=[
                    {
                        "kind": "answer",
                        "answer": answer,
                        "text": question["text"],
                        "question": question["code"],
                    }
                ],
                created_at=now(),
            )
        )
        request = {"supplement": "请继续。"}
    else:
        request = {
            "answers": [
                {"question": question["code"], "kind": "answer", "text": answer}
            ],
            "supplement": extra,
        }
    done = await wait_job(
        app, (await client.post(f"{path}/turns", json=request)).json()
    )
    assert done["status"] == "succeeded"
    assert (
        answer in seen
        and extra in seen
        and all(question["text"] not in s for s in seen)
    )
    by_text = {i["content"]: i for i in await items(client, pid)}
    for text in ["必须分析用户画像", "特定用户", "统计在线时长", "PDF格式", "仅限本地"]:
        assert (
            by_text[text]["source_kind"] == "ai"
            and by_text[text]["source_quote"] is None
        )
    for text in ["不要统计在线时长。", "允许本地归档。"]:
        assert (
            by_text[text]["source_kind"] == "user"
            and by_text[text]["source_quote"] == text
        )
        assert (
            by_text[text]["source_round"] == 2 and by_text[text]["status"] == "proposed"
        )


async def test_mock_does_not_extract_a_declined_feature(
    app: Any, client: AsyncClient
) -> None:
    pid = await create(app, client, "团队文档工具，不支持在线协作。")
    path = f"/api/v3/projects/{pid}"
    before = await items(client, pid)
    assert not any(i["content"] == "在线协作" for i in before)
    questions = (await client.get(f"{path}/conversation")).json()["questions"]
    answer = {
        "kind": "answer",
        "question": questions[0]["code"],
        "text": "没有这个要求。",
    }
    turn = (await client.post(f"{path}/turns", json={"answers": [answer]})).json()
    assert (await wait_job(app, turn))["status"] == "succeeded"
    assert await items(client, pid) == before


async def test_rewrite_cannot_inherit_an_old_user_quote(
    app: Any, client: AsyncClient
) -> None:
    pid = await create(app, client, "支持按天存储。")
    path = f"/api/v3/projects/{pid}"
    original = next(i for i in await items(client, pid) if i["group"] == "position")
    assert original["source_kind"] == "user"
    item = {
        **extracted("position", "按小时计费", original["source_quote"]),
        "code": original["code"],
    }
    gateway(app).responses["explore"] = {"understanding": "调整。", "items": [item]}
    await wait_job(
        app,
        (await client.post(f"{path}/turns", json={"supplement": "暂时保留"})).json(),
    )
    changed = next(i for i in await items(client, pid) if i["id"] == original["id"])
    assert (changed["source_kind"], changed["source_quote"]) == ("ai", None)
    item.update(content="仅限局域网", source_quote="仅限局域网")
    await wait_job(
        app,
        (await client.post(f"{path}/turns", json={"supplement": "仅限局域网"})).json(),
    )
    rebound = next(i for i in await items(client, pid) if i["id"] == original["id"])
    assert (
        rebound["source_kind"],
        rebound["source_quote"],
        rebound["source_round"],
    ) == ("user", "仅限局域网", 3)
