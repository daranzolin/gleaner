from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from gleaner.agents.base import AgentError
from gleaner.app import create_app
from gleaner.cycle import CycleRunner, Decision
from gleaner.github import BoardItem

from .conftest import FakeBackend, FakeGitHub, FakeWorkspace

BOARD = [
    BoardItem(
        item_id="PVTI_9",
        type="Issue",
        title="Fix login",
        status="Todo",
        repo="me/app",
        number=9,
        url="https://github.com/me/app/issues/9",
    ),
]
WRITES = ("issue_create", "issue_comment", "pr_create", "project_item_add", "set_status")


@pytest.fixture
def approval_db(db):
    db.save_settings({"approval_mode": "always", "reviewer_enabled": "true", "review_prs": "true"})
    return db


def two_action_plan(n1: int, n2: int) -> dict:
    return {
        "summary": "File export issue; another login issue.",
        "lookups": [],
        "actions": [
            {
                "type": "create_issue",
                "note_ids": [n1],
                "repo": "me/app",
                "title": "Add CSV export",
                "body": "Export reports as CSV.",
                "rationale": "new work",
            },
            {
                "type": "create_issue",
                "note_ids": [n2],
                "repo": "me/app",
                "title": "Login is broken",
                "body": "It breaks.",
                "rationale": "bug",
            },
        ],
        "note_outcomes": [
            {"note_id": n1, "outcome": "actioned", "message": "Filed export issue"},
            {"note_id": n2, "outcome": "actioned", "message": "Filed login issue"},
        ],
    }


REVIEW = {
    "assessment": "The login issue duplicates #9.",
    "action_reviews": [
        {
            "index": 0,
            "verdict": "revise",
            "note": "Say which reports.",
            "suggested_title": "Add CSV export to the monthly reports",
        },
        {"index": 1, "verdict": "drop", "note": "Duplicate of me/app#9."},
    ],
    "findings": [
        {
            "kind": "duplicate",
            "severity": "high",
            "message": "Action 2 duplicates the open login bug.",
            "refs": ["me/app#9"],
            "action_index": 1,
        },
        {"kind": "board", "severity": "info", "message": "Nothing else.", "refs": []},
    ],
    "questions": ["Which reports need CSV?"],
}

CLEAN_REVIEW = {
    "assessment": "Plan is sound.",
    "action_reviews": [
        {"index": 0, "verdict": "approve", "note": "ok"},
        {"index": 1, "verdict": "approve", "note": "ok"},
    ],
    "findings": [],
    "questions": [],
}


def make(db, env, backend, gh=None, ws=None):
    return CycleRunner(
        db,
        env,
        github=gh or FakeGitHub(BOARD),
        backend_factory=lambda s: backend,
        workspace=ws or FakeWorkspace(env.resolved_workspace_dir),
    )


def writes(gh):
    return [c for c in gh.calls if c[0] in WRITES]


# ---- proposal ----------------------------------------------------------------
def test_plan_waits_for_approval_with_review(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("csv export for reports"), db.add_note("login broken again")
    gh = FakeGitHub(BOARD)
    backend = FakeBackend([two_action_plan(n1, n2), REVIEW])
    cid = make(db, env, backend, gh).run()

    cycle = db.get_cycle(cid)
    assert cycle["status"] == "awaiting_approval"
    assert writes(gh) == []
    assert [db.get_note(n)["status"] for n in (n1, n2)] == ["pending", "pending"]
    acts = db.actions_for_cycle(cid)
    assert [(a["status"], a["review_verdict"]) for a in acts] == [
        ("proposed", "revise"),
        ("proposed", "drop"),
    ]
    assert acts[0]["suggested_title"] == "Add CSV export to the monthly reports"

    review = json.loads(cycle["review_json"])
    dup = review["findings"][0]
    assert dup["kind"] == "duplicate" and dup["action_id"] == acts[1]["id"]

    # The reviewer saw the plan with indices, the board, and the notes.
    rprompt = backend.prompts[1]
    assert '"index": 1' in rprompt and "Fix login" in rprompt and "login broken again" in rprompt


def test_approve_subset_with_edit(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("csv export"), db.add_note("login")
    gh = FakeGitHub(BOARD)
    r = make(db, env, FakeBackend([two_action_plan(n1, n2), REVIEW]), gh)
    cid = r.run()
    a1, a2 = db.actions_for_cycle(cid)

    assert (
        r.approve(
            cid,
            {a1["id"]: Decision(True, title="Add CSV export to monthly reports"), a2["id"]: Decision(False)},
        )
        is True
    )

    created = [c for c in gh.calls if c[0] == "issue_create"]
    assert len(created) == 1 and created[0][2] == "Add CSV export to monthly reports"
    a1, a2 = db.actions_for_cycle(cid)
    assert (a1["status"], a1["edited"], a2["status"]) == ("done", 1, "rejected")
    assert db.get_note(n1)["status"] == "done"
    n2_row = db.get_note(n2)
    assert n2_row["status"] == "skipped" and "declined" in n2_row["agent_message"]
    cycle = db.get_cycle(cid)
    assert cycle["status"] == "ok" and cycle["decided_at"]


def test_blanking_a_required_field_fails_that_action_only(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("a"), db.add_note("b")
    gh = FakeGitHub(BOARD)
    r = make(db, env, FakeBackend([two_action_plan(n1, n2), CLEAN_REVIEW]), gh)
    db.save_settings({"approval_mode": "always"})
    cid = r.run()
    a1, a2 = db.actions_for_cycle(cid)
    r.approve(cid, {a1["id"]: Decision(True, title="  "), a2["id"]: Decision(True)})
    a1, a2 = db.actions_for_cycle(cid)
    assert a1["status"] == "failed" and "title" in a1["detail"]
    assert a2["status"] == "done"


def test_revise_replans_with_feedback(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("csv export"), db.add_note("login")
    revised = {
        "summary": "Comment on #9 instead.",
        "lookups": [],
        "actions": [
            {
                "type": "comment",
                "note_ids": [n2],
                "repo": "me/app",
                "issue_number": 9,
                "body": "Seen again today.",
                "rationale": "existing",
            }
        ],
        "note_outcomes": [
            {"note_id": n1, "outcome": "no_action", "message": "Per your feedback"},
            {"note_id": n2, "outcome": "actioned", "message": "Commented on #9"},
        ],
    }
    backend = FakeBackend([two_action_plan(n1, n2), REVIEW, revised, CLEAN_REVIEW])
    gh = FakeGitHub(BOARD)
    r = make(db, env, backend, gh)
    cid = r.run()

    assert r.revise(cid, "Drop the CSV issue; comment on #9 instead.") is True
    replan = backend.prompts[2]
    assert "<user_feedback>\nDrop the CSV issue; comment on #9 instead.\n</user_feedback>" in replan
    assert "Add CSV export" in replan.split("<previous_plan>")[1]  # what they reacted to
    assert "duplicates the open login bug" in replan.split("<reviewer_critique>")[1]

    cycle = db.get_cycle(cid)
    assert cycle["status"] == "awaiting_approval" and cycle["revision"] == 1
    statuses = [a["status"] for a in db.actions_for_cycle(cid)]
    assert statuses == ["superseded", "superseded", "proposed"]
    assert writes(gh) == []
    assert db.get_note(n1)["status"] == "pending"

    (new,) = [a for a in db.actions_for_cycle(cid) if a["status"] == "proposed"]
    r.approve(cid, {new["id"]: Decision(True)})
    assert any(c[0] == "issue_comment" for c in gh.calls)
    assert db.get_note(n1)["status"] == "skipped" and db.get_note(n2)["status"] == "done"


def test_failed_revision_keeps_the_old_plan(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("a"), db.add_note("b")

    class FailOnThird(FakeBackend):
        def plan(self, prompt, schema, cwd):
            if len(self.prompts) == 2:
                self.prompts.append(prompt)
                raise AgentError("model unavailable")
            return super().plan(prompt, schema, cwd)

    r = make(db, env, FailOnThird([two_action_plan(n1, n2), REVIEW]))
    cid = r.run()
    assert r.revise(cid, "try again") is False
    cycle = db.get_cycle(cid)
    assert cycle["status"] == "awaiting_approval" and "Revision failed" in cycle["error"]
    assert [a["status"] for a in db.actions_for_cycle(cid)] == ["proposed", "proposed"]


def test_discard(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("a"), db.add_note("b")
    gh = FakeGitHub(BOARD)
    r = make(db, env, FakeBackend([two_action_plan(n1, n2), REVIEW]), gh)
    cid = r.run()
    assert r.discard(cid) is True
    assert db.get_cycle(cid)["status"] == "rejected"
    assert {a["status"] for a in db.actions_for_cycle(cid)} == {"rejected"}
    assert db.get_note(n1)["status"] == "skipped"
    assert writes(gh) == []
    assert r.approve(cid, {}) is False  # can't act on it any more


def test_no_new_cycles_while_a_plan_waits(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("a"), db.add_note("b")
    backend = FakeBackend([two_action_plan(n1, n2), REVIEW])
    r = make(db, env, backend)
    r.run()
    db.add_note("c")
    assert r.run("schedule") is None
    manual = r.run("manual")
    assert "waiting for your decision" in db.get_cycle(manual)["summary"]
    assert len(backend.prompts) == 2


# ---- approval modes ------------------------------------------------------------
def test_auto_when_clean(approval_db, env):
    db = approval_db
    db.save_settings({"approval_mode": "auto_when_clean"})
    n1, n2 = db.add_note("a"), db.add_note("b")
    gh = FakeGitHub(BOARD)
    cid = make(db, env, FakeBackend([two_action_plan(n1, n2), CLEAN_REVIEW]), gh).run()
    assert db.get_cycle(cid)["status"] == "ok"
    assert len([c for c in gh.calls if c[0] == "issue_create"]) == 2

    n3, n4 = db.add_note("c"), db.add_note("d")
    gh2 = FakeGitHub(BOARD)
    cid = make(db, env, FakeBackend([two_action_plan(n3, n4), REVIEW]), gh2).run()
    assert db.get_cycle(cid)["status"] == "awaiting_approval" and writes(gh2) == []


def test_never_mode_skips_reviewer_drops(approval_db, env):
    db = approval_db
    db.save_settings({"approval_mode": "never"})
    n1, n2 = db.add_note("a"), db.add_note("b")
    gh = FakeGitHub(BOARD)
    cid = make(db, env, FakeBackend([two_action_plan(n1, n2), REVIEW]), gh).run()
    a1, a2 = db.actions_for_cycle(cid)
    assert a1["status"] == "done"
    assert a2["status"] == "rejected" and "reviewer" in a2["detail"].lower()


def test_plan_with_nothing_to_approve_wraps_up(approval_db, env):
    db = approval_db
    nid = db.add_note("follow up on the thing")
    plan = {
        "summary": "Need detail.",
        "lookups": [],
        "actions": [],
        "note_outcomes": [{"note_id": nid, "outcome": "needs_clarification", "message": "Which thing?"}],
    }
    review = {"assessment": "Right call.", "action_reviews": [], "findings": [], "questions": []}
    cid = make(db, env, FakeBackend([plan, review])).run()
    assert db.get_cycle(cid)["status"] == "ok"
    assert db.get_note(nid)["status"] == "clarify"


def test_reviewer_failure_still_proposes(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("a"), db.add_note("b")

    class ReviewFails(FakeBackend):
        def plan(self, prompt, schema, cwd):
            if "Gleaner's reviewer" in prompt:
                self.prompts.append(prompt)
                raise AgentError("rate limited")
            return super().plan(prompt, schema, cwd)

    db.save_settings({"approval_mode": "auto_when_clean"})
    cid = make(db, env, ReviewFails([two_action_plan(n1, n2)])).run()
    cycle = db.get_cycle(cid)
    assert cycle["status"] == "awaiting_approval"  # no review => never auto-run
    assert "rate limited" in json.loads(cycle["review_json"])["error"]


def test_restart_keeps_pending_plans_and_flags_interrupted_runs(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("a"), db.add_note("b")
    cid = make(db, env, FakeBackend([two_action_plan(n1, n2), REVIEW])).run()
    db.reset_stuck()
    assert db.get_cycle(cid)["status"] == "awaiting_approval"
    assert db.get_note(n1)["status"] == "pending"

    db.update_cycle(cid, status="executing")  # simulate a crash mid-execution
    db.reset_stuck()
    assert db.get_cycle(cid)["status"] == "error"
    note = db.get_note(n1)
    assert note["status"] == "error" and "Interrupted" in note["agent_message"]


# ---- PR diff review ------------------------------------------------------------
def pr_plan(nid: int) -> dict:
    return {
        "summary": "Small rename.",
        "lookups": [],
        "actions": [
            {
                "type": "open_pr",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "Rename foo",
                "pr_instructions": "Rename foo to bar in config.py",
                "rationale": "tiny",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "PR"}],
    }


APPROVE_ONE = {
    "assessment": "Fine.",
    "action_reviews": [{"index": 0, "verdict": "approve", "note": "ok"}],
    "findings": [],
    "questions": [],
}


def test_diff_review_block_stops_push(approval_db, env):
    db = approval_db
    nid = db.add_note("rename foo")
    block = {
        "verdict": "block",
        "summary": "Deletes the config loader.",
        "comments": [{"file": "config.py", "comment": "load() removed"}],
    }
    ws = FakeWorkspace(env.resolved_workspace_dir)
    gh = FakeGitHub(BOARD)
    backend = FakeBackend([pr_plan(nid), APPROVE_ONE, block])
    r = make(db, env, backend, gh, ws)
    cid = r.run()
    (a,) = db.actions_for_cycle(cid)
    r.approve(cid, {a["id"]: Decision(True)})

    (a,) = db.actions_for_cycle(cid)
    assert a["status"] == "failed" and "Reviewer blocked" in a["detail"] and "load() removed" in a["detail"]
    assert ws.pushed == [] and not [c for c in gh.calls if c[0] == "pr_create"]
    assert "<diff>" in backend.prompts[2] and "Rename foo to bar" in backend.prompts[2]


def test_diff_review_concerns_go_in_pr_body(approval_db, env):
    db = approval_db
    nid = db.add_note("rename foo")
    concerns = {
        "verdict": "concerns",
        "summary": "Tests weren't run.",
        "comments": [{"file": "config.py", "comment": "check callers"}],
    }
    gh = FakeGitHub(BOARD)
    r = make(db, env, FakeBackend([pr_plan(nid), APPROVE_ONE, concerns]), gh)
    cid = r.run()
    (a,) = db.actions_for_cycle(cid)
    r.approve(cid, {a["id"]: Decision(True)})
    pr = next(c for c in gh.calls if c[0] == "pr_create")
    assert "### Gleaner review: needs a closer look" in pr[5] and "`config.py`: check callers" in pr[5]
    assert "Diff review: concerns" in db.actions_for_cycle(cid)[0]["detail"]


# ---- web -----------------------------------------------------------------------
@pytest.fixture
def web(approval_db, env):
    db = approval_db
    n1, n2 = db.add_note("csv export for reports"), db.add_note("login broken again")
    gh = FakeGitHub(BOARD)
    r = make(db, env, FakeBackend([two_action_plan(n1, n2), REVIEW]), gh)
    app = create_app(env, runner=r, start_scheduler=False, background=lambda fn, *a: fn(*a))
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, db=db, gh=gh, cid=r.run(), notes=(n1, n2))


def test_split_screen_shows_plan_and_review(web):
    page = web.client.get("/").text
    assert 'class="split has-plan"' in page
    assert "Needs your decision" in page
    assert "The login issue duplicates #9." in page  # assessment
    assert 'href="https://github.com/me/app/issues/9"' in page  # finding ref linked
    assert "Reviewer: recommends dropping" in page
    assert "Use the reviewer's version" in page
    assert "Which reports need CSV?" in page
    assert "In plan" in page
    a1, a2 = web.db.actions_for_cycle(web.cid)

    def box(aid):
        return re.search(rf'name="approve" value="{aid}"\s*(checked)?\s*>', page)

    assert box(a1["id"]).group(1) == "checked"  # reviewer said "revise": still pre-selected
    assert box(a2["id"]).group(1) is None  # reviewer said "drop": unselected by default


def test_approve_route(web):
    a1, _ = web.db.actions_for_cycle(web.cid)
    r = web.client.post(
        f"/cycles/{web.cid}/approve", data={"approve": [str(a1["id"])], f"title_{a1['id']}": "Edited title"}
    )
    assert r.status_code == 200
    assert [x[2] for x in web.gh.calls if x[0] == "issue_create"] == ["Edited title"]
    assert web.db.get_cycle(web.cid)["status"] == "ok"
    assert web.client.post(f"/cycles/{web.cid}/approve", data={}).status_code == 409  # no longer pending


def test_revise_and_discard_routes(web):
    assert web.client.post(f"/cycles/{web.cid}/revise", data={"feedback": "   "}).status_code == 400
    assert web.client.post(f"/cycles/{web.cid}/discard").status_code == 200
    assert web.db.get_cycle(web.cid)["status"] == "rejected"


def test_decision_routes_refuse_cross_origin(web):
    r = web.client.post(f"/cycles/{web.cid}/approve", data={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert web.db.get_cycle(web.cid)["status"] == "awaiting_approval"


def test_pending_notes_cant_be_edited_or_requeued(web):
    n1 = web.notes[0]
    assert web.client.post(f"/notes/{n1}/edit", data={"body": "x", "kind": "todo"}).status_code == 409
    assert web.client.post(f"/notes/{n1}/requeue").status_code == 409


def test_status_api_reports_stage(web):
    s = web.client.get("/api/status").json()
    assert s["stage"] == "awaiting" and s["cycle_id"] == web.cid


def test_page_after_approve_shows_progress_before_the_job_updates_the_cycle(approval_db, env):
    """The approval job starts with a slow board sync, so the redirected page
    must not depend on the job having touched the cycle yet."""
    db = approval_db
    n1, n2 = db.add_note("csv export for reports"), db.add_note("login broken again")
    r = make(db, env, FakeBackend([two_action_plan(n1, n2), REVIEW]), FakeGitHub(BOARD))
    queued: list = []
    app = create_app(env, runner=r, start_scheduler=False, background=lambda fn, *a: queued.append((fn, a)))
    with TestClient(app) as client:
        cid = r.run()
        page = client.post(f"/cycles/{cid}/approve", data={}).text  # follows the redirect
        assert "Carrying it out…" in page and 'id="decide"' not in page
        assert client.get("/api/status").json()["stage"] == "executing"
        assert client.post(f"/cycles/{cid}/approve", data={}).status_code == 409  # no double submit
        fn, a = queued.pop()
        fn(*a)  # the job runs and clears the marker
        assert db.get_cycle(cid)["status"] == "ok"
        assert client.get("/api/status").json()["stage"] == "idle"
