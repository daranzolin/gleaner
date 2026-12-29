from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gleaner.app import create_app
from gleaner.cli import main
from gleaner.cycle import CycleRunner

from .conftest import FakeBackend, FakeGitHub, FakeWorkspace


@pytest.fixture
def client(env, db):
    runner = CycleRunner(
        db,
        env,
        github=FakeGitHub(),
        backend_factory=lambda s: FakeBackend(),
        workspace=FakeWorkspace(env.resolved_workspace_dir),
    )
    app = create_app(env, runner=runner, start_scheduler=False)
    with TestClient(app) as c:
        yield c


def test_capture_and_list(client, db):
    r = client.post("/notes", data={"body": "Call Sam re: budget", "kind": "instruction", "source": "1:1"})
    assert r.status_code == 200  # followed redirect
    assert "Call Sam re: budget" in r.text
    note = db.list_notes()[0]
    assert note["kind"] == "instruction" and note["status"] == "new"


def test_html_is_escaped(client):
    r = client.post("/notes", data={"body": "<script>alert(1)</script>"})
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text


def test_cross_origin_post_refused(client, db):
    r = client.post("/notes", data={"body": "x"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/notes", json={"body": "x"}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert db.list_notes() == []


def test_foreign_host_refused(client):
    assert client.get("/", headers={"Host": "attacker.example"}).status_code == 403


def test_api_and_clarify_flow(client, db):
    r = client.post("/api/notes", json={"body": "fix it", "kind": "todo"})
    assert r.status_code == 201
    nid = r.json()["id"]
    db.set_note_status(nid, "clarify", "Fix what?")
    page = client.get("/?status=clarify")
    assert "Fix what?" in page.text
    client.post(f"/notes/{nid}/clarify", data={"answer": "the login page"})
    note = db.get_note(nid)
    assert note["status"] == "new" and "Clarification: the login page" in note["body"]


def test_settings_save(client, db, env):
    r = client.post(
        "/settings",
        data={
            "agent_backend": "command",
            "command_plan": "my-agent -",
            "interval_minutes": "7",
            "repos": "a/b",
            "dry_run": "on",
        },
    )
    assert r.status_code == 200
    s = db.runtime_settings(env)
    assert s.agent_backend == "command" and s.interval_minutes == 7 and s.dry_run is True
    assert s.allow_prs is False  # unchecked box
    assert client.post("/settings", data={"agent_backend": "nope"}).status_code == 400


def test_pages_render(client):
    for path in ("/", "/activity", "/settings", "/api/status"):
        assert client.get(path).status_code == 200


def test_cli_add_and_list(env, monkeypatch, capsys):
    monkeypatch.setenv("GLEANER_HOME", str(env.home))
    assert main(["add", "-k", "thought", "what", "if"]) == 0
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "Saved note" in out and "what if" in out
