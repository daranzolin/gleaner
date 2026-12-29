"""Local clones and per-task git worktrees.

Each PR task gets a fresh worktree on a new ``gleaner/...`` branch cut from the
remote default branch. The coding agent edits files there; Gleaner (not the
agent) commits, pushes the branch, and opens the draft PR.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .github import GitHub

log = logging.getLogger(__name__)

# Paths a background agent may never change in a PR it opens on its own.
PROTECTED_PREFIXES = (".github/workflows/", ".gitlab-ci", ".circleci/")


class GitError(RuntimeError):
    pass


def git(args: list[str], cwd: Path, timeout: int = 300) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "change"


@dataclass
class Worktree:
    repo: str
    path: Path
    branch: str
    base: str
    clone: Path


class Workspace:
    def __init__(self, root: Path, github: GitHub):
        self.root = Path(root)
        self.github = github
        (self.root / "repos").mkdir(parents=True, exist_ok=True)
        (self.root / "worktrees").mkdir(parents=True, exist_ok=True)

    def clone_path(self, repo: str) -> Path:
        return self.root / "repos" / repo.replace("/", "__")

    def ensure_clone(self, repo: str) -> Path:
        path = self.clone_path(repo)
        if not (path / ".git").exists():
            log.info("Cloning %s into %s", repo, path)
            self.github.clone(repo, path)
        git(["fetch", "--prune", "origin"], cwd=path)
        return path

    def create_worktree(self, repo: str, title: str) -> Worktree:
        clone = self.ensure_clone(repo)
        base = self.github.default_branch(repo)
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        branch = f"gleaner/{slugify(title)}-{stamp}"
        path = self.root / "worktrees" / f"{repo.replace('/', '__')}__{stamp}"
        git(["worktree", "add", "-b", branch, str(path), f"origin/{base}"], cwd=clone)
        return Worktree(repo=repo, path=path, branch=branch, base=base, clone=clone)

    def changed_files(self, wt: Worktree) -> list[str]:
        git(["add", "-A"], cwd=wt.path)
        out = git(["diff", "--cached", "--name-only"], cwd=wt.path)
        committed = git(["diff", "--name-only", f"origin/{wt.base}...HEAD"], cwd=wt.path)
        files = {f for f in (out + committed).splitlines() if f.strip()}
        return sorted(files)

    def diff(self, wt: Worktree) -> str:
        """Everything the agent changed relative to the base branch."""
        git(["add", "-A"], cwd=wt.path)
        return git(["diff", "--cached", "--stat", "--patch", f"origin/{wt.base}"], cwd=wt.path)

    def commit_and_push(self, wt: Worktree, message: str) -> None:
        git(["add", "-A"], cwd=wt.path)
        if git(["diff", "--cached", "--name-only"], cwd=wt.path).strip():
            git(["commit", "-m", message], cwd=wt.path)
        git(["push", "-u", "origin", wt.branch], cwd=wt.path)

    def remove_worktree(self, wt: Worktree, delete_branch: bool = False) -> None:
        try:
            git(["worktree", "remove", "--force", str(wt.path)], cwd=wt.clone)
        except GitError as e:
            log.warning("worktree remove failed (%s); deleting directory", e)
            shutil.rmtree(wt.path, ignore_errors=True)
            git(["worktree", "prune"], cwd=wt.clone)
        if delete_branch:
            try:
                git(["branch", "-D", wt.branch], cwd=wt.clone)
            except GitError:
                pass


def protected_changes(files: list[str]) -> list[str]:
    return [f for f in files if f.startswith(PROTECTED_PREFIXES)]
