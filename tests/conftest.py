from __future__ import annotations

from pathlib import Path

import pytest

from gleaner.agents.base import AgentBackend, CodeResult, PlanResult
from gleaner.config import Env
from gleaner.db import Database
from gleaner.github import BoardItem, ProjectInfo
from gleaner.workspace import Worktree


class FakeGitHub:
    def __init__(self, board: list[BoardItem] | None = None, project: bool = True):
        self.board = board or []
        self.project = project
        self.calls: list[tuple] = []
        self._n = 100
        self.fail_labels = False
        # repo -> overview dict; a repo mapped to None raises (unreachable).
        self.overviews: dict[str, dict | None] = {}

    def project_info(self, owner, number):
        self.calls.append(("project_info", owner, number))
        return ProjectInfo(
            id="PVT_1",
            title="Board",
            url="https://github.com/users/me/projects/1",
            status_field_id="F1",
            status_options={"todo": "o1", "in progress": "o2", "done": "o3"},
            status_names=["Todo", "In Progress", "Done"],
        )

    def project_items(self, owner, number, **kw):
        return list(self.board)

    def repo_issues(self, repo, limit=50):
        return [b for b in self.board if b.repo == repo]

    def ensure_label(self, repo, name="gleaner"):
        self.calls.append(("ensure_label", repo))

    def issue_create(self, repo, title, body, labels):
        if self.fail_labels and any(lb != "gleaner" for lb in labels):
            from gleaner.github import GhError

            raise GhError("could not add label: 'nonexistent' not found")
        self._n += 1
        self.calls.append(("issue_create", repo, title, body, tuple(labels)))
        return f"https://github.com/{repo}/issues/{self._n}"

    def issue_comment(self, repo, number, body):
        self.calls.append(("issue_comment", repo, number, body))
        return f"https://github.com/{repo}/issues/{number}#issuecomment-1"

    def issue_context(self, repo, number, max_comments=10):
        return {
            "url": f"https://github.com/{repo}/issues/{number}",
            "title": "t",
            "body": "b",
            "comments": [],
        }

    def repo_overview(self, repo):
        self.calls.append(("repo_overview", repo))
        if repo in self.overviews and self.overviews[repo] is None:
            from gleaner.github import GhError

            raise GhError("HTTP 404")
        return self.overviews.get(repo, {"description": "", "topics": [], "readme": ""})

    def item_context(self, repo, number, max_comments=10):
        self.calls.append(("item_context", repo, number))
        if number == 404:
            from gleaner.github import GhError

            raise GhError("not found")
        return {
            "ref": f"{repo}#{number}",
            "type": "Issue",
            "title": "Fix login",
            "body": "Full description",
            "comments": [{"author": "sam", "body": "Repro: clear cookies first"}],
        }

    def project_item_add(self, owner, number, url):
        self.calls.append(("project_item_add", url))
        return "PVTI_new"

    def project_item_set_status(self, project, item_id, status):
        self.calls.append(("set_status", item_id, status))
        return "o"

    def pr_create(self, repo, head, base, title, body, cwd, draft=True):
        self.calls.append(("pr_create", repo, head, base, title, body, draft))
        return f"https://github.com/{repo}/pull/7"


class FakeWorkspace:
    def __init__(self, root: Path, files: list[str] | None = None):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.files = files if files is not None else ["src/app.py"]
        self.pushed: list[str] = []
        self.removed: list[str] = []

    def create_worktree(self, repo, title):
        p = self.root / "wt"
        p.mkdir(exist_ok=True)
        return Worktree(repo=repo, path=p, branch="gleaner/x-1", base="main", clone=self.root)

    def diff(self, wt):
        return "diff --git a/src/app.py b/src/app.py\n+changed\n"

    def changed_files(self, wt):
        return list(self.files)

    def commit_and_push(self, wt, message):
        self.pushed.append(message)

    def remove_worktree(self, wt, delete_branch=False):
        self.removed.append(wt.branch)


class FakeBackend(AgentBackend):
    name = "fake"

    def __init__(
        self, plan: dict | list[dict] | None = None, code: CodeResult | None = None, raise_on_plan=None
    ):
        # A list of plans is returned one per call (the last one repeats).
        self._plans = (
            plan if isinstance(plan, list) else [plan or {"summary": "", "actions": [], "note_outcomes": []}]
        )
        self._code = code or CodeResult(summary="Changed it", testing="pytest: ok", ready=True)
        self.raise_on_plan = raise_on_plan
        self.prompts: list[str] = []
        self.code_prompts: list[str] = []

    def plan(self, prompt, schema, cwd):
        self.prompts.append(prompt)
        if self.raise_on_plan:
            raise self.raise_on_plan
        data = self._plans[min(len(self.prompts) - 1, len(self._plans) - 1)]
        return PlanResult(data=data, cost_usd=0.01)

    def code(self, prompt, cwd):
        self.code_prompts.append(prompt)
        return self._code


@pytest.fixture
def env(tmp_path) -> Env:
    return Env(home=tmp_path / "home", _env_file=None)


@pytest.fixture
def db(env) -> Database:
    d = Database(env.resolved_db_path)
    d.save_settings(
        {
            "project_owner": "@me",
            "project_number": "1",
            "repos": "me/app",
            "dry_run": "false",
            # Most tests exercise execution directly; approval tests opt back in.
            "approval_mode": "never",
            "reviewer_enabled": "false",
            "review_prs": "false",
        }
    )
    return d
