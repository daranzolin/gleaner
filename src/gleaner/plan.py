"""The plan contract between Gleaner and an agent, plus validation.

The agent proposes; Gleaner validates every action against the schema and the
guardrails (repo allowlist, per-cycle limits) before anything touches GitHub.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

ACTION_TYPES = ("create_issue", "comment", "open_pr", "set_status")
OUTCOMES = ("actioned", "needs_clarification", "no_action")

PLAN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "Two or three sentences on what this cycle does and why.",
        },
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": list(ACTION_TYPES)},
                    "note_ids": {"type": "array", "items": {"type": "integer"}},
                    "repo": {"type": "string", "description": "owner/name"},
                    "issue_number": {
                        "type": "integer",
                        "description": "Existing issue/PR number (comment, set_status; optional for open_pr).",
                    },
                    "title": {"type": "string"},
                    "body": {
                        "type": "string",
                        "description": "Markdown body (issue, comment, or PR description).",
                    },
                    "labels": {"type": "array", "items": {"type": "string"}},
                    "status": {"type": "string", "description": "Board status option name."},
                    "pr_instructions": {
                        "type": "string",
                        "description": "open_pr only: precise instructions for the coding agent.",
                    },
                    "rationale": {"type": "string"},
                },
                "required": ["type", "note_ids", "repo", "rationale"],
                "additionalProperties": False,
            },
        },
        "lookups": {
            "type": "array",
            "description": "Items to fetch in full before planning, as owner/name#number.",
            "items": {"type": "string"},
        },
        "note_outcomes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "note_id": {"type": "integer"},
                    "outcome": {"type": "string", "enum": list(OUTCOMES)},
                    "message": {"type": "string"},
                },
                "required": ["note_id", "outcome", "message"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "actions", "note_outcomes", "lookups"],
    "additionalProperties": False,
}


@dataclass
class Action:
    type: str
    note_ids: list[int]
    repo: str
    rationale: str = ""
    issue_number: int | None = None
    title: str = ""
    body: str = ""
    labels: list[str] = field(default_factory=list)
    status: str = ""
    pr_instructions: str = ""
    rejected: str = ""  # set when a guardrail refuses this action


@dataclass
class NoteOutcome:
    note_id: int
    outcome: str
    message: str


@dataclass
class Plan:
    summary: str
    actions: list[Action]
    outcomes: list[NoteOutcome]
    lookups: list[tuple[str, int]] = field(default_factory=list)


class PlanError(ValueError):
    pass


def _int_or_none(v) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_plan(data: dict, valid_note_ids: set[int]) -> Plan:
    if not isinstance(data, dict):
        raise PlanError("Plan is not an object")
    actions: list[Action] = []
    for raw in data.get("actions") or []:
        if not isinstance(raw, dict):
            continue
        a = Action(
            type=str(raw.get("type", "")),
            note_ids=[int(n) for n in raw.get("note_ids") or [] if _int_or_none(n) is not None],
            repo=str(raw.get("repo", "")).strip().removeprefix("https://github.com/").strip("/"),
            rationale=str(raw.get("rationale", "")),
            issue_number=_int_or_none(raw.get("issue_number")),
            title=str(raw.get("title", "")).strip(),
            body=str(raw.get("body", "")).strip(),
            labels=[str(lb) for lb in raw.get("labels") or []],
            status=str(raw.get("status", "")).strip(),
            pr_instructions=str(raw.get("pr_instructions", "")).strip(),
        )
        a.note_ids = [n for n in a.note_ids if n in valid_note_ids]
        a.rejected = _shape_problem(a)
        actions.append(a)

    outcomes: list[NoteOutcome] = []
    seen: set[int] = set()
    for raw in data.get("note_outcomes") or []:
        nid = _int_or_none(raw.get("note_id")) if isinstance(raw, dict) else None
        if nid is None or nid not in valid_note_ids or nid in seen:
            continue
        outcome = str(raw.get("outcome", ""))
        if outcome not in OUTCOMES:
            continue
        seen.add(nid)
        outcomes.append(NoteOutcome(nid, outcome, str(raw.get("message", ""))))
    return Plan(
        summary=str(data.get("summary", "")),
        actions=actions,
        outcomes=outcomes,
        lookups=parse_lookups(data.get("lookups") or []),
    )


_LOOKUP = re.compile(r"^(?:https://github\.com/)?([\w.-]+/[\w.-]+?)(?:#|/(?:issues|pull)/)(\d+)$")


def parse_lookups(raw: list) -> list[tuple[str, int]]:
    """'owner/name#12' or an issue/PR URL -> ('owner/name', 12); junk dropped."""
    out: list[tuple[str, int]] = []
    for r in raw:
        m = _LOOKUP.match(str(r).strip())
        if m and (m.group(1), int(m.group(2))) not in out:
            out.append((m.group(1), int(m.group(2))))
    return out


def _shape_problem(a: Action) -> str:
    if a.type not in ACTION_TYPES:
        return f"unknown action type {a.type!r}"
    if "/" not in a.repo:
        return "repo must be owner/name"
    if a.type == "create_issue" and not (a.title and a.body):
        return "create_issue needs title and body"
    if a.type == "comment" and not (a.issue_number and a.body):
        return "comment needs issue_number and body"
    if a.type == "set_status" and not (a.issue_number and a.status):
        return "set_status needs issue_number and status"
    if a.type == "open_pr" and not (a.title and a.pr_instructions):
        return "open_pr needs title and pr_instructions"
    return ""


def apply_guardrails(
    plan: Plan,
    allowed_repos: set[str],
    max_actions: int,
    max_prs: int,
    allow_prs: bool,
    can_set_status: bool,
) -> None:
    """Mark actions that may not run. Mutates ``plan.actions`` in place."""
    allowed_lower = {r.lower() for r in allowed_repos}
    executed = 0
    prs = 0
    for a in plan.actions:
        if a.rejected:
            continue
        if a.repo.lower() not in allowed_lower:
            a.rejected = f"repo {a.repo} is not on the board or in the configured repo list"
        elif a.type == "open_pr" and not allow_prs:
            a.rejected = "opening PRs is disabled in Settings"
        elif a.type == "open_pr" and prs >= max_prs:
            a.rejected = f"PR limit for one cycle ({max_prs}) reached"
        elif a.type == "set_status" and not can_set_status:
            a.rejected = "no GitHub Project configured, so there is no board status to set"
        elif executed >= max_actions:
            a.rejected = f"action limit for one cycle ({max_actions}) reached"
        if a.rejected:
            continue
        executed += 1
        if a.type == "open_pr":
            prs += 1
