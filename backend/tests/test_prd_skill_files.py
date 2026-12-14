"""Replay the file-only Skill without starting the app or importing its settings."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from backend.schemas import DimensionScoreInput
from backend.v3.models import Reviewer
from backend.v3.rubric import RUBRICS, reviewer_score, rubric_block

SKILL = Path(__file__).resolve().parents[2] / ".claude/skills/prd-workbench"
SCRIPT = SKILL / "scripts/workbench.py"
DEMO = SKILL / "examples/fee-change"
PRD = DEMO / "PRD.md"
REVIEW = DEMO / "review.json"


def run(*args: str | Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-IB", SCRIPT, *args],
        env={"ENABLE_MOCK_LLM": "true", "DATABASE_PATH": ":memory:"},
        capture_output=True,
        timeout=20,
        check=False,
    )


def write_packet(tmp_path: Path, packet: dict[str, Any]) -> Path:
    path = tmp_path / "review.json"
    path.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
    return path


def test_pending_patch_replays_without_writing_inputs(tmp_path: Path) -> None:
    data = PRD.read_bytes()
    decision_data = REVIEW.read_bytes()
    draft, review = tmp_path / "PRD.md", tmp_path / "review.json"
    draft.write_bytes(data)
    review.write_bytes(decision_data)
    sha = run("base", draft)
    assert sha.returncode == 0, sha.stderr
    assert sha.stdout.decode().strip() == json.loads(decision_data)["base_sha256"]
    preview = run("preview", draft, review)
    assert preview.returncode == 0, preview.stderr
    assert preview.stdout == (DEMO / "pending.diff").read_bytes()
    # Inspect only the replacement lines; protected text may be diff context.
    added = [
        line[1:]
        for line in preview.stdout.decode().splitlines()[2:]
        if line.startswith("+")
    ]
    assert added == [
        "生效后的新交易按交易金额的 15% 计收手续费。",
        "生效后提交一笔 100.00 元的新交易，预览手续费应为 15.00 元。",
    ]
    assert draft.read_bytes() == data and review.read_bytes() == decision_data
    assert set(tmp_path.iterdir()) == {draft, review}


def test_patch_names_the_selected_draft_not_an_unrelated_prd(tmp_path: Path) -> None:
    draft = tmp_path / "settlement.md"
    draft.write_bytes(PRD.read_bytes())
    result = run("preview", draft, REVIEW)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(b"--- a/settlement.md\n+++ b/settlement.md\n")


def test_new_human_edit_invalidates_entire_round(tmp_path: Path) -> None:
    draft = tmp_path / "PRD.md"
    current = PRD.read_bytes() + "\n人工新句：退款另案。\n".encode()
    draft.write_bytes(current)
    result = run("preview", draft, REVIEW)
    assert result.returncode != 0 and b"PRD changed" in result.stderr
    assert not result.stdout and draft.read_bytes() == current


def test_revocations_and_undecided_edits_produce_no_patch(tmp_path: Path) -> None:
    packet = json.loads(REVIEW.read_bytes())
    packet["human_turns"]["synthetic-revoke"] = "撤回本轮费率与验收两项改动。"
    for key, status in (("rate", "rejected"), ("acceptance", "deferred")):
        packet["decisions"].append(
            {
                "finding": key,
                "status": status,
                "turn": "synthetic-revoke",
                "quote": packet["human_turns"]["synthetic-revoke"],
            }
        )
    result = run("preview", PRD, write_packet(tmp_path, packet))
    assert result.returncode == 0 and result.stdout == b""
    # A new round from the blank template cannot imply any approvals either.
    blank = json.loads((SKILL / "templates/review.json").read_bytes())
    blank["base_sha256"] = packet["base_sha256"]
    result = run("preview", PRD, write_packet(tmp_path, blank))
    assert result.returncode == 0 and result.stdout == b""


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("protected", b"protected"),
        ("duplicate-line", b"ambiguous target"),
        ("outside-domain", b"reviewer's domain"),
        ("absent-evidence", b"evidence"),
        ("invented-quote", b"decision quote"),
        ("rejected-edit", b"only accepted/modified"),
        ("line-endings", b"LF"),
    ],
)
def test_invalid_round_fails_closed(
    tmp_path: Path, mutation: str, reason: bytes
) -> None:
    packet = json.loads(REVIEW.read_bytes())
    rate = next(f for f in packet["findings"] if f["id"] == "rate")
    data = PRD.read_bytes()
    if mutation == "protected":
        packet["protected_lines"].append(rate["evidence"])
    elif mutation == "duplicate-line":
        data += (rate["evidence"] + "\n").encode()
    elif mutation == "outside-domain":
        rate["category"] = "security_privacy"
    elif mutation == "absent-evidence":
        rate["evidence"] = "正文并没有这一行。"
    elif mutation == "invented-quote":
        packet["decisions"][1]["quote"] = "用户没有说过。"
    elif mutation == "rejected-edit":
        packet["decisions"][0]["replacement"] = "重算历史流水。"
    elif mutation == "line-endings":
        data = data.replace(b"\n", b"\r\n")
    draft = tmp_path / "PRD.md"
    draft.write_bytes(data)
    packet["base_sha256"] = hashlib.sha256(data).hexdigest()
    result = run("preview", draft, write_packet(tmp_path, packet))
    assert result.returncode != 0 and reason in result.stderr
    assert result.stdout == b"" and draft.read_bytes() == data


def test_offline_rubric_and_scores_use_the_web_kernel(tmp_path: Path) -> None:
    role = Reviewer.PRODUCT
    rubric = run("rubric", role.value)
    assert rubric.returncode == 0 and rubric.stdout.decode().strip() == rubric_block(
        role
    )
    inputs = [
        DimensionScoreInput(dimension=dim.id, score=i + 1, rationale="合成维度输入")
        for i, dim in enumerate(RUBRICS[role])
    ]
    path = tmp_path / "dimensions.json"
    for dimensions in (inputs, inputs[:-1]):
        path.write_text(
            json.dumps([d.model_dump() for d in dimensions]), encoding="utf-8"
        )
        result = run("score", role.value, path)
        web_score = reviewer_score(role, dimensions)
        label = web_score if web_score is not None else "unscored"
        assert (
            result.returncode == 0
            and result.stdout.decode().strip() == f"product: {label}"
        )
    path.write_text('{"overall_score": 99}', encoding="utf-8")
    result = run("score", role.value, path)
    assert result.returncode != 0 and not result.stdout
