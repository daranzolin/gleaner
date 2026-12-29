from __future__ import annotations

import json
import re

from gleaner.agents.base import AgentError
from gleaner.board import BoardCache, note_refs, related_items, scope_for
from gleaner.cycle import CycleRunner
from gleaner.github import BoardItem
from gleaner.prompts import board_index, build_plan_prompt

from .conftest import FakeBackend, FakeGitHub, FakeWorkspace


def item(n: int, title: str, status: str = "Todo", body: str = "", repo: str = "me/app", **kw) -> BoardItem:
    return BoardItem(
        item_id=f"PVTI_{n}",
        type="Issue",
        title=title,
        status=status,
        repo=repo,
        number=n,
        url=f"https://github.com/{repo}/issues/{n}",
        body=body,
        **kw,
    )


def section(prompt: str, tag: str) -> str:
    """The data section itself. Tag names also appear mid-line in the
    instructions; the sections start on their own line."""
    m = re.search(rf"^<{tag}>\n(.*?)^</{tag}>", prompt, re.MULTILINE | re.DOTALL)
    assert m, f"no <{tag}> section"
    return m.group(1)


def kinds(changes):
    return sorted((c.item.number, c.kind, tuple(c.fields)) for c in changes)


# ---- sync & diff -----------------------------------------------------------
def test_first_look_then_diffs(db, env):
    gh = FakeGitHub([item(1, "A"), item(2, "B"), item(3, "C")])
    cache = BoardCache(db, gh)
    s = db.runtime_settings(env)

    snap = cache.sync(s)
    assert snap.first_look and snap.changes == [] and len(snap.items) == 3
    cache.mark_planned(snap.scope, snap.seq)

    snap = cache.sync(s)  # nothing changed (and in the same second: seq-based, not time-based)
    assert not snap.first_look and snap.changes == []

    gh.board = [item(1, "A renamed"), item(3, "C", status="Done"), item(4, "D")]  # 2 removed
    snap = cache.sync(s)
    assert kinds(snap.changes) == [
        (1, "changed", ("title",)),
        (2, "left_board", ()),
        (3, "changed", ("status",)),
        (4, "added", ()),
    ]
    assert [i.number for i in snap.open_items] == [1, 4]


def test_unseen_changes_accumulate_until_planner_looks(db, env):
    gh = FakeGitHub([item(1, "A")])
    cache = BoardCache(db, gh)
    s = db.runtime_settings(env)
    snap = cache.sync(s)
    cache.mark_planned(snap.scope, snap.seq)

    gh.board = [item(1, "A", status="In Progress")]
    cache.sync(s)  # planner didn't run (e.g. no notes)
    gh.board = [item(1, "A v2", status="In Progress", labels=["bug"])]
    snap = cache.sync(s)
    assert kinds(snap.changes) == [(1, "changed", ("status", "title", "labels"))]

    cache.mark_planned(snap.scope, snap.seq)
    assert cache.sync(s).changes == []


def test_removed_item_that_returns_is_added_again(db, env):
    gh = FakeGitHub([item(1, "A"), item(2, "B")])
    cache = BoardCache(db, gh)
    s = db.runtime_settings(env)
    first = cache.sync(s)
    cache.mark_planned(first.scope, first.seq)
    gh.board = [item(1, "A")]
    snap = cache.sync(s)
    cache.mark_planned(snap.scope, snap.seq)
    gh.board = [item(1, "A"), item(2, "B")]
    assert kinds(cache.sync(s).changes) == [(2, "added", ())]


def test_scopes_are_separate(db, env):
    s = db.runtime_settings(env)
    assert scope_for(s) == "project:@me/1"
    db.save_settings({"project_number": "0", "repos": "me/app, Me/Other"})
    s2 = db.runtime_settings(env)
    assert scope_for(s2) == "repos:me/app,me/other"
    gh = FakeGitHub([item(1, "A")])
    cache = BoardCache(db, gh)
    cache.sync(s)
    assert cache.sync(s2).first_look  # its own history
    assert cache.stats(scope_for(s))["total"] == 1


def test_stats(db, env):
    gh = FakeGitHub([item(1, "A"), item(2, "B", status="Done")])
    cache = BoardCache(db, gh)
    s = db.runtime_settings(env)
    snap = cache.sync(s)
    cache.mark_planned(snap.scope, snap.seq)
    gh.board.append(item(3, "C"))
    cache.sync(s)
    st = cache.stats(snap.scope)
    assert (st["total"], st["open"], st["pending_changes"]) == (3, 2, 1)


# ---- relevance -------------------------------------------------------------
def test_note_refs():
    assert note_refs("see #12 and me/app#3, also https://github.com/o/r/pull/9") == {
        ("", 12),
        ("me/app", 3),
        ("o/r", 9),
    }


def test_related_items_ranks_refs_and_rare_words():
    board = [item(n, f"Routine dbt model cleanup {n}", body="dbt model") for n in range(1, 40)]
    board += [
        item(50, "Add CSV export to the reports page", body="Users want to download reports"),
        item(51, "Fix login cookie expiry"),
        item(7, "Unrelated", repo="me/other"),
    ]
    notes = [
        {"body": "supervisor: reports need a csv export before Friday"},
        {"body": "the login thing #51 is about cookies", "repo_hint": "me/app"},
        {"body": "dbt model"},  # words everywhere on this board: weak signal
    ]
    got = [i.number for i in related_items(notes, board, per_note=2)]
    assert got[:2] == [51, 50]
    assert 7 not in got
    assert len(got) <= 2 + 2 + 2


def test_related_items_empty_inputs():
    assert related_items([], [item(1, "A")]) == []
    assert related_items([{"body": "x"}], []) == []


# ---- prompt ----------------------------------------------------------------
def test_prompt_uses_compact_index_and_limited_detail(db, env):
    long_body = "Lorem ipsum dolor sit amet. " * 40
    board = [item(n, f"Ticket number {n}", body=long_body) for n in range(1, 301)]
    board.append(item(400, "Old shipped thing", status="Done", body=long_body))
    board.append(item(401, "Add CSV export", body="export reports as csv"))
    gh = FakeGitHub(board)
    cache = BoardCache(db, gh)
    s = db.runtime_settings(env)
    snap = cache.sync(s)
    notes = [{"id": 1, "kind": "todo", "created_at": "2026-12-29", "body": "csv export please"}]
    prompt = build_plan_prompt(
        notes=notes,
        snapshot=snap,
        related=related_items(notes, snap.open_items),
        repos=["me/app"],
        statuses=["Todo", "Done"],
        max_actions=10,
        max_prs=1,
        allow_prs=True,
        max_lookups=8,
    )
    index = section(prompt, "board_index")
    assert "me/app#1 [Todo] Ticket number 1" in index
    assert "Old shipped thing" not in index  # Done items aren't indexed
    assert "Lorem ipsum" not in index
    related = section(prompt, "related_items")
    assert "export reports as csv" in related and "Ticket number" not in related
    assert "First look" in prompt
    # Full-JSON version of the same board for comparison.
    full = json.dumps([b.as_prompt_dict() for b in snap.open_items], indent=1)
    assert len(prompt) * 5 < len(full)


def test_index_marks_types_and_labels():
    pr = BoardItem(
        "PVTI_x", "PullRequest", "Speed up", status="Review", repo="me/app", number=8, labels=["perf"]
    )
    draft = BoardItem("PVTI_abcdefgh12345678", "DraftIssue", "Idea", status="Todo")
    text = board_index([pr, draft])
    assert "me/app#8 [Review] Speed up (PR) {perf}" in text
    assert "draft:12345678 [Todo] Idea (draft)" in text


# ---- cycle integration -----------------------------------------------------
def make_runner(db, env, backend, gh):
    return CycleRunner(
        db,
        env,
        github=gh,
        backend_factory=lambda s: backend,
        workspace=FakeWorkspace(env.resolved_workspace_dir),
    )


def test_review_mode_only_calls_model_when_board_changes(db, env):
    db.save_settings({"review_board_without_notes": "true"})
    gh = FakeGitHub([item(1, "A")])
    backend = FakeBackend()
    r = make_runner(db, env, backend, gh)

    assert r.run("schedule") is None  # first look: baseline only
    assert r.run("schedule") is None  # no changes
    assert backend.prompts == []

    gh.board.append(item(2, "Duplicate of A"))
    cid = r.run("schedule")
    assert cid is not None and len(backend.prompts) == 1
    assert "Duplicate of A" in section(backend.prompts[0], "board_changes")
    assert "No new notes this cycle" in backend.prompts[0]
    assert r.run("schedule") is None  # planner has seen it now

    manual = r.run("manual")
    assert db.get_cycle(manual)["status"] == "skipped"


def test_planner_failure_keeps_changes_pending(db, env):
    gh = FakeGitHub([item(1, "A")])
    ok = FakeBackend()
    db.add_note("first")
    make_runner(db, env, ok, gh).run()

    gh.board.append(item(2, "New thing"))
    db.add_note("second")
    make_runner(db, env, FakeBackend(raise_on_plan=AgentError("boom")), gh).run()

    retry = FakeBackend()
    make_runner(db, env, retry, gh).run()  # note "second" was released back to the queue
    assert "New thing" in section(retry.prompts[0], "board_changes")


def test_board_sync_failure_leaves_notes_queued(db, env):
    from gleaner.github import GhError

    class Broken(FakeGitHub):
        def project_items(self, *a, **kw):
            raise GhError("HTTP 502")

    nid = db.add_note("x")
    backend = FakeBackend()
    cid = make_runner(db, env, backend, Broken()).run()
    assert "Could not read the board" in db.get_cycle(cid)["error"]
    assert db.get_note(nid)["status"] == "new" and backend.prompts == []


def test_lookup_round_trip(db, env):
    nid = db.add_note("add the cookie repro to the login issue")
    gh = FakeGitHub([item(9, "Fix login")])
    first = {
        "summary": "",
        "actions": [],
        "note_outcomes": [],
        "lookups": ["me/app#9", "evil/x#1", "me/app#404"],
    }
    final = {
        "summary": "Comment with repro",
        "lookups": [],
        "actions": [
            {
                "type": "comment",
                "note_ids": [nid],
                "repo": "me/app",
                "issue_number": 9,
                "body": "Repro steps",
                "rationale": "r",
            }
        ],
        "note_outcomes": [{"note_id": nid, "outcome": "actioned", "message": "Commented"}],
    }
    backend = FakeBackend([first, final])
    cid = make_runner(db, env, backend, gh).run()

    assert len(backend.prompts) == 2
    looked = [c for c in gh.calls if c[0] == "item_context"]
    assert looked == [("item_context", "me/app", 9), ("item_context", "me/app", 404)]  # evil/x refused
    second = backend.prompts[1]
    assert "Repro: clear cookies first" in second and "could not fetch" in second
    assert "This is the final pass" in second
    # Pass 2 shares pass 1's prefix through the notes, so prompt caching can reuse it.
    p1 = backend.prompts[0]
    cut = p1.index("</notes>")
    assert second[:cut] == p1[:cut]

    cycle = db.get_cycle(cid)
    assert cycle["status"] == "ok" and cycle["lookups"] == 2 and cycle["prompt_chars"] > 0
    assert any(c[0] == "issue_comment" for c in gh.calls)
    assert db.get_note(nid)["status"] == "done"


def test_lookups_disabled_means_one_pass(db, env):
    db.save_settings({"planner_lookups": "false"})
    db.add_note("x")
    backend = FakeBackend({"summary": "", "actions": [], "note_outcomes": [], "lookups": ["me/app#9"]})
    gh = FakeGitHub([item(9, "Fix login")])
    make_runner(db, env, backend, gh).run()
    assert len(backend.prompts) == 1 and "Lookups are not available" in backend.prompts[0]
    assert not [c for c in gh.calls if c[0] == "item_context"]
