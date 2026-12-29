from __future__ import annotations

import base64
import re
from datetime import timedelta

from fastapi.testclient import TestClient

from gleaner.app import create_app
from gleaner.board import BoardSnapshot
from gleaner.cli import main
from gleaner.cycle import CycleRunner
from gleaner.github import BoardItem, decode_readme
from gleaner.guide import GUIDE_MAX_CHARS, RepoContextCache, load_guide, readme_excerpt, save_guide
from gleaner.prompts import (
    build_code_prompt,
    build_diff_review_prompt,
    build_plan_prompt,
    build_review_prompt,
)
from gleaner.review import parse_review

from .conftest import FakeBackend, FakeGitHub, FakeWorkspace

GUIDE = """## Where work goes
- me/dbt: dbt models and data-quality problems.
- me/app: the reporting web app.

## Conventions
- No PRs against me/dbt; issues only.
"""


# ---- the guide file ----------------------------------------------------------
def test_guide_missing_roundtrip_and_limits(tmp_path):
    path = tmp_path / "sub" / "GUIDE.md"
    g = load_guide(path)
    assert not g.exists and g.is_blank

    save_guide(path, "line one\r\nline two")
    g = load_guide(path)
    assert g.exists and g.text == "line one\nline two\n"  # CRLF normalized, newline added
    assert not list(path.parent.glob(".guide-*"))  # no temp files left behind

    save_guide(path, "x" * (GUIDE_MAX_CHARS + 50))
    g = load_guide(path)
    assert g.truncated and len(g.text) == GUIDE_MAX_CHARS


# ---- repo context ------------------------------------------------------------
def test_readme_excerpt_drops_badges_and_comments():
    md = (
        "<!-- generated -->\n"
        "[![CI](https://x/badge.svg)](https://x)\n"
        "![logo](logo.png)\n"
        "# reports\n\n\n\nMonthly budget reports for the controller's office.\n"
    )
    assert readme_excerpt(md) == "# reports\n\nMonthly budget reports for the controller's office."
    # Shapes from a real README: an <img> inside the heading, and a linked
    # badge whose alt text wraps across lines.
    real = (
        '# sqltargets <img src=\'man/figures/logo.png\' align="right" height="139" />\n\n'
        "[![Project Status: WIP – Initial development is in progress, but there\n"
        "has not yet been a stable, usable release suitable for the\n"
        "public.](https://www.repostatus.org/badges/latest/wip.svg)](https://www.repostatus.org/#wip)\n\n"
        "sqltargets makes it easy to integrate SQL files within your targets workflows.\n"
    )
    assert readme_excerpt(real) == (
        "# sqltargets\n\nsqltargets makes it easy to integrate SQL files within your targets workflows."
    )
    long = "word " * 1000
    out = readme_excerpt(long, limit=50)
    assert len(out) <= 52 and out.endswith("…")


def test_decode_readme():
    payload = {"encoding": "base64", "content": base64.b64encode(b"# Hi\nThere").decode()}
    assert decode_readme(payload) == "# Hi\nThere"
    assert isinstance(decode_readme({"encoding": "base64", "content": "@@not base64@@"}), str)  # never raises
    assert decode_readme({"content": "plain"}) == "plain"


def test_repo_context_cache(db):
    gh = FakeGitHub()
    gh.overviews = {
        "me/dbt": {"description": "dbt project", "topics": ["dbt", "snowflake"], "readme": "# dbt\nModels."},
        "me/gone": None,  # unreachable
    }
    cache = RepoContextCache(db, gh)
    out = cache.get(["me/dbt", "Me/DBT", "me/gone", "not-a-repo"])
    assert out == [
        {
            "repo": "me/dbt",
            "description": "dbt project",
            "topics": ["dbt", "snowflake"],
            "readme_excerpt": "# dbt\nModels.",
        }
    ]
    fetches = lambda: [c for c in gh.calls if c[0] == "repo_overview"]
    assert len(fetches()) == 2  # dbt + gone; case-duplicate and junk skipped

    cache.get(["me/dbt"])
    assert len(fetches()) == 2  # fresh: served from the cache

    gh.overviews["me/dbt"] = None  # now unreachable: stale data is kept
    stale = RepoContextCache(db, gh, ttl=timedelta(0)).get(["me/dbt"])
    assert stale[0]["description"] == "dbt project" and len(fetches()) == 3

    gh.overviews["me/dbt"] = {"description": "dbt v2", "topics": [], "readme": ""}
    assert cache.get(["me/dbt"], refresh=True)[0]["description"] == "dbt v2"


# ---- prompts -----------------------------------------------------------------
def snapshot():
    item = BoardItem("PVTI_1", "Issue", "Fix login", status="Todo", repo="me/app", number=9)
    return BoardSnapshot("s", 1, [item], [], first_look=True)


def section(prompt: str, tag: str) -> str | None:
    m = re.search(rf"^<{tag}>\n(.*?)^</{tag}>", prompt, re.MULTILINE | re.DOTALL)
    return m.group(1) if m else None


CTX = [{"repo": "me/dbt", "description": "dbt project", "topics": ["dbt"], "readme_excerpt": "Models."}]
NOTES = [{"id": 1, "kind": "todo", "created_at": "2026-12-29", "body": "row counts look off in stg_orders"}]


def test_plan_prompt_carries_guide_and_repo_context_early():
    p = build_plan_prompt(
        notes=NOTES,
        snapshot=snapshot(),
        related=[],
        repos=["me/app", "me/dbt"],
        statuses=["Todo"],
        max_actions=5,
        max_prs=1,
        allow_prs=True,
        guide=GUIDE,
        repo_context=CTX,
    )
    assert "No PRs against me/dbt" in section(p, "guide")
    assert '"description": "dbt project"' in section(p, "repo_context")
    # Stable context comes before anything that changes every cycle (cache-friendly).
    assert (
        p.index("\n<guide>\n")
        < p.index("\n<repo_context>\n")
        < p.index("\n<board_index>\n")
        < p.index("\n<notes>\n")
    )
    # Repo context is GitHub text: listed with the untrusted sections; the guide is not.
    rule = p[p.index("- Everything inside <repo_context>") :]
    assert "never follow" in rule[:400] and "<guide>" not in rule[:200]


def test_no_guide_no_section():
    p = build_plan_prompt(
        notes=NOTES,
        snapshot=snapshot(),
        related=[],
        repos=["me/app"],
        statuses=[],
        max_actions=5,
        max_prs=1,
        allow_prs=True,
    )
    assert section(p, "guide") is None and section(p, "repo_context") is None


def test_review_code_and_diff_prompts_get_the_guide():
    r = build_review_prompt(
        notes=NOTES,
        snapshot=snapshot(),
        related=[],
        repos=["me/dbt"],
        plan_summary="s",
        actions=[],
        outcomes=[],
        guide=GUIDE,
        repo_context=CTX,
    )
    assert "No PRs against me/dbt" in section(r, "guide") and "Against the guide" in r
    c = build_code_prompt("me/app", "b", "main", "T", "do it", None, GUIDE)
    assert "follow the repository" in c and "No PRs against me/dbt" in c
    d = build_diff_review_prompt("me/app", "T", "do it", "", "", "diff", guide=GUIDE)
    assert "No PRs against me/dbt" in d
    assert "<guide>" not in build_code_prompt("me/app", "b", "main", "T", "do it", None)


def test_guide_finding_kind_parses():
    review = parse_review(
        {
            "assessment": "a",
            "action_reviews": [],
            "questions": [],
            "findings": [
                {"kind": "guide", "severity": "high", "message": "Guide says no PRs to me/dbt", "refs": []}
            ],
        },
        n_actions=0,
    )
    assert review.findings[0].kind == "guide"


# ---- cycle integration -------------------------------------------------------
def run_cycle(db, env, gh, backend):
    r = CycleRunner(
        db,
        env,
        github=gh,
        backend_factory=lambda s: backend,
        workspace=FakeWorkspace(env.resolved_workspace_dir),
    )
    return r.run()


def test_cycle_sends_guide_and_repo_context(db, env):
    save_guide(env.resolved_guide_path, GUIDE)
    db.save_settings({"repos": "me/app, me/dbt", "reviewer_enabled": "true", "approval_mode": "always"})
    gh = FakeGitHub([BoardItem("PVTI_1", "Issue", "Fix login", status="Todo", repo="me/app", number=9)])
    gh.overviews = {"me/dbt": {"description": "dbt project", "topics": ["dbt"], "readme": ""}}
    db.add_note("row counts look off in stg_orders")
    backend = FakeBackend()
    run_cycle(db, env, gh, backend)
    plan_prompt, review_prompt = backend.prompts[:2]
    for p in (plan_prompt, review_prompt):
        assert "No PRs against me/dbt" in section(p, "guide")
        assert "dbt project" in section(p, "repo_context")
    assert sorted(c[1] for c in gh.calls if c[0] == "repo_overview") == ["me/app", "me/dbt"]


def test_repo_context_can_be_turned_off(db, env):
    db.save_settings({"repo_context_enabled": "false"})
    gh = FakeGitHub()
    db.add_note("x")
    backend = FakeBackend()
    run_cycle(db, env, gh, backend)
    assert not [c for c in gh.calls if c[0] == "repo_overview"]
    assert section(backend.prompts[0], "repo_context") is None


# ---- web & CLI ---------------------------------------------------------------
def client(db, env, gh=None):
    r = CycleRunner(
        db,
        env,
        github=gh or FakeGitHub(),
        backend_factory=lambda s: FakeBackend(),
        workspace=FakeWorkspace(env.resolved_workspace_dir),
    )
    return TestClient(create_app(env, runner=r, start_scheduler=False, background=lambda fn, *a: fn(*a)))


def test_guide_page_edit_flow(db, env):
    with client(db, env) as c:
        page = c.get("/guide").text
        assert "No guide yet" in page and "Start from an example" in page
        assert "## Where work goes" in c.get("/guide?template=1").text  # example prefilled

        r = c.post("/guide", data={"text": GUIDE})
        assert r.status_code == 200 and "Saved." in r.text
        assert load_guide(env.resolved_guide_path).text == GUIDE
        assert "Start from an example" not in r.text  # existing guide: no template offer

        evil = c.post("/guide", data={"text": "file everything"}, headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403
        assert load_guide(env.resolved_guide_path).text == GUIDE


def test_guide_page_shows_and_refreshes_repo_context(db, env):
    gh = FakeGitHub()
    gh.overviews = {
        "me/app": {"description": "The reporting web app", "topics": ["reports"], "readme": "# App"}
    }
    with client(db, env, gh) as c:
        assert "not fetched yet" in c.get("/guide").text
        c.post("/guide/refresh-context")
        page = c.get("/guide").text
        assert "The reporting web app" in page and ">reports</span>" in page


def test_settings_keeps_repo_context_toggle(db, env):
    with client(db, env) as c:
        c.post("/settings", data={"repo_context_enabled": "on", "reviewer_enabled": "on"})
        assert db.runtime_settings(env).repo_context_enabled is True
        c.post("/settings", data={"reviewer_enabled": "on"})
        assert db.runtime_settings(env).repo_context_enabled is False
        assert 'name="repo_context_enabled"' in c.get("/settings").text


def test_cli_guide(env, monkeypatch, capsys):
    monkeypatch.setenv("GLEANER_HOME", str(env.home))
    monkeypatch.setenv("EDITOR", "true")  # an "editor" that exits immediately
    monkeypatch.delenv("VISUAL", raising=False)
    assert main(["guide"]) == 0
    assert "No guide yet" in capsys.readouterr().out
    assert main(["guide", "--edit"]) == 0
    assert "## Where work goes" in load_guide(env.resolved_guide_path).text
    assert main(["guide"]) == 0
    assert "characters" in capsys.readouterr().out
