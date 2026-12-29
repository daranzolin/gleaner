"""GitHub access through the ``gh`` CLI.

Gleaner owns every GitHub *write*; agents only plan and edit files. Using
``gh`` means Gleaner reuses the user's existing authentication and never stores
a token itself. All calls pass argument lists (never a shell string).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

DONE_STATUSES = {"done", "closed", "complete", "completed", "shipped", "won't do", "wont do"}
BODY_PREVIEW_CHARS = 800
GLEANER_LABEL = "gleaner"


class GhError(RuntimeError):
    pass


@dataclass
class BoardItem:
    item_id: str
    type: str  # Issue | PullRequest | DraftIssue
    title: str
    status: str = ""
    repo: str = ""
    number: int | None = None
    url: str = ""
    body: str = ""
    labels: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """Stable identity across fetches: the board item id, else repo#number."""
        return self.item_id or f"{self.repo}#{self.number}"

    @property
    def ref(self) -> str:
        """How the planner refers to the item."""
        if self.repo and self.number:
            return f"{self.repo}#{self.number}"
        return f"draft:{self.item_id[-8:]}" if self.item_id else self.title[:30]

    @property
    def is_done(self) -> bool:
        return self.status.strip().lower() in DONE_STATUSES

    def content_hash(self) -> str:
        """Changes whenever anything the planner would see changes."""
        blob = json.dumps(
            [self.type, self.title, self.status, sorted(self.labels), self.body, self.repo, self.number],
            ensure_ascii=False,
        )
        return hashlib.sha256(blob.encode()).hexdigest()[:20]

    def as_prompt_dict(self) -> dict:
        d = {
            "type": self.type,
            "repo": self.repo,
            "number": self.number,
            "title": self.title,
            "status": self.status,
            "url": self.url,
            "labels": self.labels,
            "body_preview": self.body[:BODY_PREVIEW_CHARS],
        }
        return {k: v for k, v in d.items() if v not in (None, "", [])}


@dataclass
class ProjectInfo:
    id: str
    title: str
    url: str
    status_field_id: str = ""
    status_options: dict[str, str] = field(default_factory=dict)  # lower(name) -> option id
    status_names: list[str] = field(default_factory=list)


class GitHub:
    def __init__(self, gh_path: str | None = None, timeout: int = 120):
        self.gh = gh_path or shutil.which("gh") or "gh"
        self.timeout = timeout

    # ---- plumbing --------------------------------------------------------
    def run(self, args: list[str], stdin: str | None = None, cwd: Path | None = None) -> str:
        log.debug("gh %s", " ".join(args))
        try:
            proc = subprocess.run(
                [self.gh, *args],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=cwd,
            )
        except FileNotFoundError as e:
            raise GhError("GitHub CLI `gh` not found on PATH") from e
        except subprocess.TimeoutExpired as e:
            raise GhError(f"gh {' '.join(args[:3])} timed out") from e
        if proc.returncode != 0:
            raise GhError((proc.stderr or proc.stdout).strip() or f"gh exited {proc.returncode}")
        return proc.stdout

    def run_json(self, args: list[str]) -> object:
        out = self.run(args)
        return json.loads(out) if out.strip() else None

    # ---- health ----------------------------------------------------------
    def auth_scopes(self) -> tuple[bool, list[str], str]:
        """Returns (logged_in, scopes, message)."""
        try:
            proc = subprocess.run([self.gh, "auth", "status"], capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            return False, [], "`gh` is not installed"
        text = proc.stdout + proc.stderr
        scopes: list[str] = []
        for line in text.splitlines():
            if "Token scopes:" in line:
                raw = line.split("Token scopes:", 1)[1]
                scopes = [s.strip().strip("'\"") for s in raw.split(",") if s.strip()]
        return proc.returncode == 0, scopes, text.strip()

    # ---- projects --------------------------------------------------------
    def project_info(self, owner: str, number: int) -> ProjectInfo:
        view = self.run_json(["project", "view", str(number), "--owner", owner, "--format", "json"])
        assert isinstance(view, dict)
        info = ProjectInfo(id=view.get("id", ""), title=view.get("title", ""), url=view.get("url", ""))
        fields_ = self.run_json(["project", "field-list", str(number), "--owner", owner, "--format", "json"])
        for f in (fields_ or {}).get("fields", []):
            if f.get("name", "").lower() == "status" and f.get("options"):
                info.status_field_id = f.get("id", "")
                info.status_options = {o["name"].lower(): o["id"] for o in f["options"]}
                info.status_names = [o["name"] for o in f["options"]]
        return info

    def project_items(
        self, owner: str, number: int, limit: int = 1000, include_done: bool = False
    ) -> list[BoardItem]:
        """Every item on the board (gh pages through them; ~1 API call per 100).

        The limit counts Done items too, so it's set well above the open count."""
        data = self.run_json(
            [
                "project",
                "item-list",
                str(number),
                "--owner",
                owner,
                "--format",
                "json",
                "--limit",
                str(limit),
            ]
        )
        items: list[BoardItem] = []
        for raw in (data or {}).get("items", []):
            item = parse_board_item(raw)
            if not include_done and item.is_done:
                continue
            items.append(item)
        return items

    def project_item_add(self, owner: str, number: int, url: str) -> str:
        data = self.run_json(
            ["project", "item-add", str(number), "--owner", owner, "--url", url, "--format", "json"]
        )
        return (data or {}).get("id", "") if isinstance(data, dict) else ""

    def project_item_set_status(self, project: ProjectInfo, item_id: str, status: str) -> str:
        option = project.status_options.get(status.strip().lower())
        if not option or not project.status_field_id:
            raise GhError(
                f"Status {status!r} is not an option on the board (options: {project.status_names})"
            )
        self.run(
            [
                "project",
                "item-edit",
                "--id",
                item_id,
                "--project-id",
                project.id,
                "--field-id",
                project.status_field_id,
                "--single-select-option-id",
                option,
            ]
        )
        return option

    # ---- repos / issues --------------------------------------------------
    def repo_issues(self, repo: str, limit: int = 300) -> list[BoardItem]:
        data = self.run_json(
            [
                "issue",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--limit",
                str(limit),
                "--json",
                "number,title,body,labels,url",
            ]
        )
        return [
            BoardItem(
                item_id="",
                type="Issue",
                title=i.get("title", ""),
                repo=repo,
                number=i.get("number"),
                url=i.get("url", ""),
                body=i.get("body") or "",
                labels=[lb.get("name", "") for lb in i.get("labels") or []],
                status="open",
            )
            for i in (data or [])
        ]

    def repo_overview(self, repo: str) -> dict:
        """Description, topics, and README text (empty if the repo has none)."""
        meta = self.run_json(["repo", "view", repo, "--json", "description,repositoryTopics"])
        meta = meta if isinstance(meta, dict) else {}
        topics = [
            t.get("name", "") if isinstance(t, dict) else str(t) for t in meta.get("repositoryTopics") or []
        ]
        try:
            payload = self.run_json(["api", f"repos/{repo}/readme"])
            readme = decode_readme(payload) if isinstance(payload, dict) else ""
        except GhError:  # 404: no README
            readme = ""
        return {
            "description": meta.get("description") or "",
            "topics": [t for t in topics if t],
            "readme": readme,
        }

    def default_branch(self, repo: str) -> str:
        out = self.run(["repo", "view", repo, "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"])
        return out.strip() or "main"

    def ensure_label(self, repo: str, name: str = GLEANER_LABEL) -> None:
        try:
            self.run(
                [
                    "label",
                    "create",
                    name,
                    "-R",
                    repo,
                    "--color",
                    "C2E0C6",
                    "--description",
                    "Filed or touched by Gleaner",
                    "--force",
                ]
            )
        except GhError as e:  # Caller falls back to filing without the label.
            log.warning("Could not ensure label %s on %s: %s", name, repo, e)
            raise

    def issue_create(self, repo: str, title: str, body: str, labels: list[str]) -> str:
        args = ["issue", "create", "-R", repo, "--title", title, "--body-file", "-"]
        for lb in labels:
            args += ["--label", lb]
        return self.run(args, stdin=body).strip().splitlines()[-1]

    def issue_comment(self, repo: str, number: int, body: str) -> str:
        out = self.run(["issue", "comment", str(number), "-R", repo, "--body-file", "-"], stdin=body)
        return out.strip().splitlines()[-1] if out.strip() else ""

    def issue_context(self, repo: str, number: int, max_comments: int = 10) -> dict:
        data = self.run_json(
            ["issue", "view", str(number), "-R", repo, "--json", "title,body,comments,url,state"]
        )
        assert isinstance(data, dict)
        comments = data.get("comments") or []
        data["comments"] = [
            {"author": (c.get("author") or {}).get("login", ""), "body": c.get("body", "")[:2000]}
            for c in comments[-max_comments:]
        ]
        return data

    def item_context(self, repo: str, number: int, max_comments: int = 10) -> dict:
        """Issue or PR with its recent comments (for planner lookups)."""
        try:
            data = self.issue_context(repo, number, max_comments)
            data["type"] = "Issue"
        except GhError:
            data = self.run_json(
                ["pr", "view", str(number), "-R", repo, "--json", "title,body,comments,url,state"]
            )
            assert isinstance(data, dict)
            data["type"] = "PullRequest"
            data["comments"] = [
                {"author": (c.get("author") or {}).get("login", ""), "body": c.get("body", "")[:2000]}
                for c in (data.get("comments") or [])[-max_comments:]
            ]
        data["ref"] = f"{repo}#{number}"
        return data

    def pr_create(
        self, repo: str, head: str, base: str, title: str, body: str, cwd: Path, draft: bool = True
    ) -> str:
        args = [
            "pr",
            "create",
            "-R",
            repo,
            "--head",
            head,
            "--base",
            base,
            "--title",
            title,
            "--body-file",
            "-",
        ]
        if draft:
            args.append("--draft")
        return self.run(args, stdin=body, cwd=cwd).strip().splitlines()[-1]

    def clone(self, repo: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.run(["repo", "clone", repo, str(dest), "--", "--filter=blob:none"])


def decode_readme(payload: dict) -> str:
    """GitHub's README endpoint returns the file base64-encoded."""
    if payload.get("encoding") != "base64" or not payload.get("content"):
        return str(payload.get("content") or "")
    try:
        return base64.b64decode(payload["content"]).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""


def parse_board_item(raw: dict) -> BoardItem:
    content = raw.get("content") or {}
    repo = content.get("repository") or raw.get("repository") or ""
    if isinstance(repo, dict):
        repo = repo.get("nameWithOwner") or repo.get("name") or ""
    # gh sometimes returns a full URL for repository.
    if isinstance(repo, str) and repo.startswith("https://github.com/"):
        repo = repo.removeprefix("https://github.com/")
    labels = raw.get("labels") or []
    return BoardItem(
        item_id=raw.get("id", ""),
        type=content.get("type") or raw.get("type") or "",
        title=content.get("title") or raw.get("title") or "",
        status=str(raw.get("status") or ""),
        repo=repo,
        number=content.get("number"),
        url=content.get("url", ""),
        body=content.get("body") or "",
        labels=[lb if isinstance(lb, str) else lb.get("name", "") for lb in labels],
    )
