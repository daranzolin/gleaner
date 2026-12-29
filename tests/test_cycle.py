from __future__ import annotations

from gleaner.agents.base import AgentError, CodeResult
from gleaner.cycle import CycleRunner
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


def runner(db, env, backend, gh=None, ws=None, tmp=None):
    return CycleRunner(
        db,
        env,
        github=gh or FakeGitHub(BOARD),
        backend_factory=lambda s: backend,
        workspace=ws or FakeWorkspace(env.resolved_workspace_dir),
    )


def test_create_issue_comment_and_outcomes(db, env):
    n1 = db.add_note("standup: add CSV export to reports", "todo", "standup")
    n2 = db.add_note("login bug is actually a cookie issue", "thought")
    n3 = db.add_note("maybe we should rethink everything", "thought")
    n4 = db.add_note("ping about the thing", "instruction")
    plan = {
        "summary": "File export issue, add context to login bug.",
        "actions": [
            {
                "type": "create_issue",
                "note_ids": [n1],
                "repo": "me/app",
                "title": "Add CSV export",
                "body": "Context...\n- [ ] export",
                "labels": ["enhancement"],
                "status": "Todo",
                "rationale": "new work",
            },
            {
                "type": "comment",
                "note_ids": [n2],
                "repo": "me/app",
                "issue_number": 9,
                "body": "Root cause looks like cookies.",
                "rationale": "existing item",
            },
        ],
        "note_outcomes": [
            {"note_id": n1, "outcome": "actioned", "message": "Filed"},
            {"note_id": n2, "outcome": "actioned", "message": "Commented on #9"},
            {"note_id": n3, "outcome": "no_action", "message": "Musing"},
            {"note_id": n4, "outcome": "needs_clarification", "message": "Which thing?"},
        ],
    }
    gh = FakeGitHub(BOARD)
    backend = FakeBackend(plan)
    cid = runner(db, env, backend, gh).run("manual")

    cycle = db.get_cycle(cid)
    assert cycle["status"] == "ok", cycle["error"]
    kinds = [c[0] for c in gh.calls]
    assert "issue_create" in kinds and "issue_comment" in kinds
    create = next(c for c in gh.calls if c[0] == "issue_create")
    assert create[4] == ("gleaner", "enhancement")
    assert "Filed by Gleaner" in create[3] and "#" + str(n1) not in create[3].split("---")[-1]
    assert ("set_status", "PVTI_new", "Todo") in gh.calls

    assert db.get_note(n1)["status"] == "done"
    assert db.get_note(n2)["status"] == "done"
    assert db.get_note(n3)["status"] == "skipped"
    clar = db.get_note(n4)
    assert clar["status"] == "clarify" and clar["agent_message"] == "Which thing?"

    # The prompt carries notes and the board; board text is fenced as data.
    prompt = backend.prompts[0]
    assert "add CSV export" in prompt and "Fix login" in prompt and "<board_index>" in prompt

    acts = db.actions_for_notes([n1])[n1]
    assert acts[0]["url"].startswith("https://github.com/me/app/issues/")


def test_dry_run_sends_nothing(db, env):
    db.save_settings({"dry_run": "true"})
    nid = db.add_note("add a readme")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "create_issue",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "README",
                "body": "b",
                "rationale": "r",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "Would file"}],
    }
    gh = FakeGitHub(BOARD)
    cid = runner(db, env, FakeBackend(plan), gh).run()
    assert not [c for c in gh.calls if c[0] in ("issue_create", "issue_comment", "pr_create")]
    assert db.actions_for_cycle(cid)[0]["status"] == "dry_run"
    note = db.get_note(nid)
    assert note["status"] == "done" and note["agent_message"].startswith("Dry run")
    assert db.requeue_dry_run() == 1
    assert db.get_note(nid)["status"] == "new"


def test_guardrails_reject_unknown_repo_and_limits(db, env):
    db.save_settings({"max_actions_per_cycle": "1"})
    nid = db.add_note("two things")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "create_issue",
                "note_ids": [nid],
                "repo": "evil/repo",
                "title": "x",
                "body": "y",
                "rationale": "r",
            },
            {
                "type": "create_issue",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "a",
                "body": "b",
                "rationale": "r",
            },
            {
                "type": "create_issue",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "c",
                "body": "d",
                "rationale": "r",
            },
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "ok"}],
    }
    gh = FakeGitHub(BOARD)
    cid = runner(db, env, FakeBackend(plan), gh).run()
    statuses = [(a["repo"], a["status"]) for a in db.actions_for_cycle(cid)]
    assert statuses == [("evil/repo", "skipped"), ("me/app", "done"), ("me/app", "skipped")]
    assert len([c for c in gh.calls if c[0] == "issue_create"]) == 1
    assert db.get_note(nid)["status"] == "done"


def test_pr_links_issue_created_in_same_plan(db, env):
    nid = db.add_note("rename the foo flag to bar in config.py")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "open_pr",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "Rename foo to bar",
                "pr_instructions": "In config.py rename foo -> bar",
                "rationale": "small",
            },
            {
                "type": "create_issue",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "Rename foo",
                "body": "b",
                "rationale": "track",
            },
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "PR opened"}],
    }
    gh = FakeGitHub(BOARD)
    ws = FakeWorkspace(env.resolved_workspace_dir)
    backend = FakeBackend(plan)
    cid = runner(db, env, backend, gh, ws).run()
    assert db.get_cycle(cid)["status"] == "ok"
    pr = next(c for c in gh.calls if c[0] == "pr_create")
    assert pr[6] is True  # draft
    assert "Refs #101" in pr[5]
    assert ws.pushed and "Refs #101" in ws.pushed[0]
    assert ws.removed == ["gleaner/x-1"]
    assert "rename foo -> bar" in backend.code_prompts[0]


def test_pr_refuses_protected_paths_and_declines(db, env):
    nid = db.add_note("tweak CI")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "open_pr",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "CI",
                "pr_instructions": "edit workflow",
                "rationale": "r",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "ok"}],
    }
    gh = FakeGitHub(BOARD)
    ws = FakeWorkspace(env.resolved_workspace_dir, files=[".github/workflows/ci.yml"])
    cid = runner(db, env, FakeBackend(plan), gh, ws).run()
    act = db.actions_for_cycle(cid)[0]
    assert act["status"] == "failed" and "protected" in act["detail"]
    assert not ws.pushed and ws.removed
    assert db.get_note(nid)["status"] == "error"

    db.requeue_note(nid)
    declined = FakeBackend(plan, code=CodeResult(summary="Not safe", ready=False))
    cid = runner(db, env, declined, gh, FakeWorkspace(env.resolved_workspace_dir)).run()
    assert "declined" in db.actions_for_cycle(cid)[0]["detail"]


def test_prs_disabled(db, env):
    db.save_settings({"allow_prs": "false"})
    nid = db.add_note("x")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "open_pr",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "t",
                "pr_instructions": "i",
                "rationale": "r",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "ok"}],
    }
    cid = runner(db, env, FakeBackend(plan)).run()
    assert "disabled" in db.actions_for_cycle(cid)[0]["detail"]


def test_agent_failure_returns_notes_and_gives_up(db, env):
    nid = db.add_note("x")
    backend = FakeBackend(raise_on_plan=AgentError("boom"))
    for _ in range(3):
        cid = runner(db, env, backend).run()
        assert db.get_cycle(cid)["status"] == "error"
    assert db.get_note(nid)["status"] == "error"


def test_unaddressed_note_is_requeued(db, env):
    nid = db.add_note("x")
    runner(db, env, FakeBackend({"summary": "", "actions": [], "note_outcomes": []})).run()
    note = db.get_note(nid)
    assert note["status"] == "new" and note["attempts"] == 1


def test_bad_label_falls_back(db, env):
    nid = db.add_note("x")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "create_issue",
                "note_ids": [nid],
                "repo": "me/app",
                "title": "t",
                "body": "b",
                "labels": ["nonexistent"],
                "rationale": "r",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "ok"}],
    }
    gh = FakeGitHub(BOARD)
    gh.fail_labels = True
    runner(db, env, FakeBackend(plan), gh).run()
    create = next(c for c in gh.calls if c[0] == "issue_create")
    assert create[4] == ("gleaner",)


def test_scheduled_run_skips_when_no_notes(db, env):
    backend = FakeBackend()
    assert runner(db, env, backend).run("schedule") is None
    assert backend.prompts == []


def test_set_status_on_board_item(db, env):
    nid = db.add_note("login fix shipped")
    plan = {
        "summary": "s",
        "actions": [
            {
                "type": "set_status",
                "note_ids": [nid],
                "repo": "me/app",
                "issue_number": 9,
                "status": "Done",
                "rationale": "shipped",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "Moved to Done"}],
    }
    gh = FakeGitHub(BOARD)
    runner(db, env, FakeBackend(plan), gh).run()
    assert ("set_status", "PVTI_9", "Done") in gh.calls
