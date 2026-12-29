"""The reviewer: an independent agent pass that critiques the planner's
proposal before the user approves it, and critiques a coding agent's diff
before Gleaner pushes it.

The reviewer runs through the same ``AgentBackend.plan`` contract (prompt in,
schema-matching JSON out), so it works with any backend.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

VERDICTS = ("approve", "revise", "drop")
FINDING_KINDS = ("duplicate", "unnecessary", "scope", "implementation", "missing", "guide", "risk", "board")
SEVERITIES = ("info", "warn", "high")
DIFF_VERDICTS = ("ok", "concerns", "block")

REVIEW_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "assessment": {
            "type": "string",
            "description": "One to three sentences: your overall read of the plan.",
        },
        "action_reviews": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": "The action's index in <plan>."},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "note": {"type": "string", "description": "Why - one or two sentences."},
                    "suggested_title": {"type": "string"},
                    "suggested_body": {"type": "string"},
                },
                "required": ["index", "verdict", "note"],
                "additionalProperties": False,
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(FINDING_KINDS)},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "message": {"type": "string"},
                    "refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Board items involved, as owner/name#number.",
                    },
                    "action_index": {"type": "integer"},
                },
                "required": ["kind", "severity", "message", "refs"],
                "additionalProperties": False,
            },
        },
        "questions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Only what the user alone can answer.",
        },
    },
    "required": ["assessment", "action_reviews", "findings", "questions"],
    "additionalProperties": False,
}

DIFF_REVIEW_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(DIFF_VERDICTS)},
        "summary": {"type": "string"},
        "comments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"file": {"type": "string"}, "comment": {"type": "string"}},
                "required": ["file", "comment"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "summary", "comments"],
    "additionalProperties": False,
}


@dataclass
class ActionReview:
    index: int
    verdict: str
    note: str = ""
    suggested_title: str = ""
    suggested_body: str = ""


@dataclass
class Finding:
    kind: str
    severity: str
    message: str
    refs: list[str] = field(default_factory=list)
    action_index: int | None = None


@dataclass
class Review:
    assessment: str
    actions: dict[int, ActionReview]
    findings: list[Finding]
    questions: list[str]

    @property
    def clean(self) -> bool:
        """Nothing for the user to weigh in on."""
        return (
            all(r.verdict == "approve" for r in self.actions.values())
            and not any(f.severity in ("warn", "high") for f in self.findings)
            and not self.questions
        )

    def to_dict(self) -> dict:
        return {
            "assessment": self.assessment,
            "action_reviews": [asdict(r) for r in self.actions.values()],
            "findings": [asdict(f) for f in self.findings],
            "questions": self.questions,
        }


def parse_review(data: dict, n_actions: int) -> Review:
    """Tolerant parse: drop entries that don't fit rather than fail the cycle."""
    if not isinstance(data, dict):
        data = {}
    actions: dict[int, ActionReview] = {}
    for raw in data.get("action_reviews") or []:
        if not isinstance(raw, dict):
            continue
        try:
            idx = int(raw.get("index"))
        except (TypeError, ValueError):
            continue
        verdict = str(raw.get("verdict", ""))
        if not 0 <= idx < n_actions or verdict not in VERDICTS or idx in actions:
            continue
        actions[idx] = ActionReview(
            index=idx,
            verdict=verdict,
            note=str(raw.get("note", "")).strip(),
            suggested_title=str(raw.get("suggested_title", "") or "").strip(),
            suggested_body=str(raw.get("suggested_body", "") or "").strip(),
        )
    findings: list[Finding] = []
    for raw in data.get("findings") or []:
        if not isinstance(raw, dict):
            continue
        kind, sev = str(raw.get("kind", "")), str(raw.get("severity", ""))
        msg = str(raw.get("message", "")).strip()
        if kind not in FINDING_KINDS or sev not in SEVERITIES or not msg:
            continue
        ai = raw.get("action_index")
        try:
            ai = int(ai) if ai is not None and 0 <= int(ai) < n_actions else None
        except (TypeError, ValueError):
            ai = None
        findings.append(
            Finding(kind, sev, msg, [str(r) for r in raw.get("refs") or [] if str(r).strip()], ai)
        )
    order = {s: i for i, s in enumerate(reversed(SEVERITIES))}
    findings.sort(key=lambda f: order[f.severity])
    questions = [str(q).strip() for q in data.get("questions") or [] if str(q).strip()]
    return Review(
        assessment=str(data.get("assessment", "")).strip(),
        actions=actions,
        findings=findings,
        questions=questions,
    )


def review_from_json(d: dict | None) -> Review | None:
    """Rebuild a stored review (indices were validated when it was first parsed)."""
    return parse_review(d, n_actions=10**6) if d else None


@dataclass
class DiffReview:
    verdict: str
    summary: str
    comments: list[dict]

    def markdown(self) -> str:
        """Section appended to the PR description."""
        if self.verdict == "ok" and not self.comments:
            return f"### Gleaner review\n{self.summary}"
        lines = [
            f"### Gleaner review: {'needs a closer look' if self.verdict != 'ok' else 'ok'}",
            self.summary,
        ]
        lines += [f"- `{c['file']}`: {c['comment']}" for c in self.comments]
        return "\n".join(lines)


def parse_diff_review(data: dict) -> DiffReview:
    if not isinstance(data, dict):
        data = {}
    verdict = str(data.get("verdict", ""))
    if verdict not in DIFF_VERDICTS:
        verdict = "concerns"  # unknown answer: push, but flag it
    comments = [
        {"file": str(c.get("file", "")), "comment": str(c.get("comment", ""))}
        for c in data.get("comments") or []
        if isinstance(c, dict) and c.get("comment")
    ]
    return DiffReview(verdict=verdict, summary=str(data.get("summary", "")).strip(), comments=comments)
