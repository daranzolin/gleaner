from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from gleaner.agents.base import AgentError, extract_json_object
from gleaner.agents.command import CommandBackend
from gleaner.config import Env, RuntimeSettings
from gleaner.github import parse_board_item
from gleaner.plan import PLAN_SCHEMA, parse_plan
from gleaner.prompts import footer
from gleaner.workspace import Workspace, git, protected_changes, slugify


def test_extract_json_variants():
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('Here you go:\n```json\n{"a": {"b": "}"}}\n```\nDone') == {"a": {"b": "}"}}
    assert extract_json_object('blah {"x": [1, 2]} trailing') == {"x": [1, 2]}
    with pytest.raises(AgentError):
        extract_json_object("no json here")


def test_parse_plan_drops_unknown_notes_and_flags_bad_shapes():
    plan = parse_plan(
        {
            "summary": "s",
            "actions": [
                {"type": "comment", "note_ids": [1, 99], "repo": "https://github.com/a/b", "rationale": "r"},
                {"type": "teleport", "note_ids": [1], "repo": "a/b", "rationale": "r"},
            ],
            "note_outcomes": [
                {"note_id": 1, "outcome": "actioned", "message": "m"},
                {"note_id": 1, "outcome": "no_action", "message": "dupe"},
                {"note_id": 42, "outcome": "actioned", "message": "unknown"},
            ],
        },
        valid_note_ids={1, 2},
    )
    assert plan.actions[0].note_ids == [1]
    assert plan.actions[0].repo == "a/b"
    assert "issue_number" in plan.actions[0].rejected
    assert "unknown action" in plan.actions[1].rejected
    assert [o.note_id for o in plan.outcomes] == [1]


def test_schema_is_strict_json_schema():
    assert PLAN_SCHEMA["additionalProperties"] is False
    json.dumps(PLAN_SCHEMA)


def test_footer_has_no_issue_autolinks():
    assert "#" not in footer([3, 4], 7)
    assert "notes 3, 4" in footer([3, 4], 7)


def test_runtime_settings_precedence(tmp_path):
    env = Env(home=tmp_path, interval_minutes=15, dry_run=False, _env_file=None)
    s = RuntimeSettings.from_sources(env, {"interval_minutes": "5", "repos": "a/b, c/d\ne/f"})
    assert s.interval_minutes == 5
    assert s.dry_run is False
    assert s.repo_list == ["a/b", "c/d", "e/f"]


def test_blank_home_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("GLEANER_HOME", "")
    monkeypatch.setenv("GLEANER_DB_PATH", " ")
    env = Env(_env_file=None)
    assert env.home == Path.home() / ".gleaner"
    assert env.resolved_db_path == Path.home() / ".gleaner" / "gleaner.db"


def test_parse_board_item_shapes():
    item = parse_board_item(
        {
            "id": "PVTI_1",
            "status": "In Progress",
            "labels": ["bug"],
            "content": {
                "type": "Issue",
                "title": "T",
                "number": 4,
                "body": "B",
                "repository": "https://github.com/o/r",
                "url": "u",
            },
        }
    )
    assert (item.repo, item.number, item.status, item.labels) == ("o/r", 4, "In Progress", ["bug"])


def test_slug_and_protected():
    assert slugify("Fix: the  Login/Bug!!") == "fix-the-login-bug"
    assert protected_changes(["a.py", ".github/workflows/x.yml"]) == [".github/workflows/x.yml"]


def test_command_backend_round_trip(tmp_path):
    script = tmp_path / "agent.py"
    script.write_text(
        "import sys, json\n"
        "prompt = sys.stdin.read()\n"
        "schema = json.load(open(sys.argv[1]))\n"
        "assert 'note_outcomes' in schema['properties']\n"
        "print('thinking...')\n"
        "print('```json')\n"
        "print(json.dumps({'summary': prompt[:5], 'actions': [], 'note_outcomes': []}))\n"
        "print('```')\n"
    )
    b = CommandBackend(
        plan_command=f"{sys.executable} {script} {{schema_file}}",
        code_command=f"{sys.executable} -c \"print('edited')\"",
    )
    res = b.plan("hello world", PLAN_SCHEMA, tmp_path)
    assert res.data["summary"] == "hello"
    code = b.code("do it", tmp_path)
    assert code.ready and code.summary == "edited"


def test_workspace_worktree_lifecycle(tmp_path):
    """Real git: clone from a local 'remote', branch, edit, commit, push."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "T")):
        git(["config", k, v], cwd=seed)
    (seed / "a.txt").write_text("one\n")
    git(["add", "."], cwd=seed)
    git(["commit", "-qm", "init"], cwd=seed)
    git(["remote", "add", "origin", str(remote)], cwd=seed)
    git(["push", "-q", "origin", "main"], cwd=seed)

    class LocalGH:
        def default_branch(self, repo):
            return "main"

        def clone(self, repo, dest):
            subprocess.run(["git", "clone", "-q", str(remote), str(dest)], check=True)
            for k, v in (("user.email", "t@example.com"), ("user.name", "T")):
                git(["config", k, v], cwd=dest)

    ws = Workspace(tmp_path / "ws", LocalGH())
    wt = ws.create_worktree("o/r", "Change the thing")
    assert wt.branch.startswith("gleaner/change-the-thing-")
    (wt.path / "a.txt").write_text("two\n")
    (wt.path / "b.txt").write_text("new\n")
    assert ws.changed_files(wt) == ["a.txt", "b.txt"]
    ws.commit_and_push(wt, "Change the thing")
    branches = git(["branch", "--list"], cwd=remote)
    assert wt.branch in branches
    ws.remove_worktree(wt, delete_branch=True)
    assert not wt.path.exists()
