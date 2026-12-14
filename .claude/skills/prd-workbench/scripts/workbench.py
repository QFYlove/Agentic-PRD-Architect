"""Read-only adapter: turn a human-reviewed file packet into a pending diff."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import sys
from pathlib import Path
from typing import Annotated

# Import from this checkout, not from the directory containing the input files.
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from backend.schemas import DimensionScoreInput  # noqa: E402
from backend.v3.models import (  # noqa: E402
    PRD_REVIEWERS,
    USER_FINDING_STATUSES,
    FindingStatus,
    Reviewer,
)
from backend.v3.rubric import (  # noqa: E402
    CATEGORIES,
    resolve_dimension,
    reviewer_score,
    rubric_block,
)
from backend.v3.rules import evidence_found, quote_in  # noqa: E402
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter  # noqa: E402

Text = Annotated[str, Field(pattern=r"\S")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Observation(Record):
    id: Text
    reviewer: Reviewer
    category: Text
    evidence: Text  # Exact, complete Markdown line, not a line number.
    problem: Text
    suggestion: Text


class Decision(Record):
    finding: Text
    status: FindingStatus
    turn: Text
    quote: Text
    replacement: Text | None = None  # Only for an explicitly accepted edit.


class Round(Record):
    base_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    protected_lines: list[Text]
    human_turns: dict[str, Text]
    findings: list[Observation]
    decisions: list[Decision]  # Append in order; the latest human decision governs.


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def preview(data: bytes, packet: Round, filename: str) -> str:
    if not filename.isprintable():
        raise ValueError("cannot represent the input filename in a diff header")
    if fingerprint(data) != packet.base_sha256:
        raise ValueError("PRD changed since review; keep the human draft and re-anchor")
    text = data.decode("utf-8")
    if "\r" in text or not text.endswith("\n"):
        raise ValueError(
            "preview needs LF and a final newline; never normalize in place"
        )
    before = text[:-1].split("\n")
    protected = set(packet.protected_lines)
    if protected.difference(before):
        raise ValueError("a protected line is missing from the base")

    by_id: dict[str, Observation] = {}
    for f in packet.findings:
        if f.id in by_id:
            raise ValueError(f"{f.id}: duplicate finding")
        if f.reviewer not in PRD_REVIEWERS or f.category not in CATEGORIES[f.reviewer]:
            raise ValueError(f"{f.id}: category outside this reviewer's domain")
        if not evidence_found(f.evidence, before) or f.evidence not in before:
            raise ValueError(f"{f.id}: evidence is not a verbatim line of the PRD")
        by_id[f.id] = f

    latest: dict[str, Decision] = {}
    for d in packet.decisions:
        if d.finding not in by_id or d.status not in USER_FINDING_STATUSES:
            raise ValueError(f"{d.finding}: unknown finding or invalid human decision")
        turn = packet.human_turns.get(d.turn, "")
        if d.quote not in turn or not quote_in(d.quote, [turn]):
            raise ValueError(
                f"{d.finding}: decision quote missing from cited human turn"
            )
        if (d.status in (FindingStatus.ACCEPTED, FindingStatus.MODIFIED)) != (
            d.replacement is not None
        ):
            raise ValueError(
                f"{d.finding}: only accepted/modified edits take replacement"
            )
        latest[d.finding] = d

    after = before.copy()
    touched: set[str] = set()
    for key, d in latest.items():
        if d.replacement is None:
            continue
        anchor = by_id[key].evidence
        if anchor in protected or anchor in touched or before.count(anchor) != 1:
            raise ValueError(f"{key}: protected, overlapping or ambiguous target line")
        if "\n" in d.replacement or "\r" in d.replacement or d.replacement == anchor:
            raise ValueError(f"{key}: expected one changed replacement line")
        after[before.index(anchor)] = d.replacement
        touched.add(anchor)

    # The human's input basename, never a target path supplied by the review packet.
    return "".join(
        difflib.unified_diff(
            [line + "\n" for line in before],
            [line + "\n" for line in after],
            fromfile=f"a/{filename}",
            tofile=f"b/{filename}",
        )
    )


def main() -> int:
    # Keep one parser for every read-only operation; none can apply or publish.
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    for name in ("base", "preview"):
        cmd = subs.add_parser(name)
        cmd.add_argument("prd", type=Path)
        if name == "preview":
            cmd.add_argument("round", type=Path)
    for name in ("rubric", "score"):
        cmd = subs.add_parser(name)
        cmd.add_argument("role", choices=[r.value for r in PRD_REVIEWERS])
        if name == "score":
            cmd.add_argument("dimensions", type=Path)
    args = parser.parse_args()
    try:
        if args.cmd == "base":
            print(fingerprint(args.prd.read_bytes()))
        elif args.cmd == "preview":
            packet = Round.model_validate_json(args.round.read_bytes())
            sys.stdout.buffer.write(
                preview(args.prd.read_bytes(), packet, args.prd.name).encode("utf-8")
            )
        elif args.cmd == "rubric":
            print(rubric_block(Reviewer(args.role)))
        else:
            role = Reviewer(args.role)
            dimensions = TypeAdapter(list[DimensionScoreInput]).validate_json(
                args.dimensions.read_bytes()
            )
            ids = [resolve_dimension(role, d.dimension) for d in dimensions]
            if None in ids or len(ids) != len(set(ids)):
                raise ValueError("unknown or duplicate reviewer dimension")
            value = reviewer_score(role, dimensions)
            print(f"{role.value}: {value if value is not None else 'unscored'}")
    except (OSError, ValueError) as exc:
        print(f"workbench: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
