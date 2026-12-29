"""Context the agents get about the user's world, beyond notes and the board.

* The **guide**: a Markdown file the user writes (where work goes, team
  conventions, what not to file). It's the user's own words, so the agents
  treat it as instructions.
* **Repo context**: each allowed repo's GitHub description, topics, and the
  opening of its README, fetched and cached for a day. It fills in routing
  information before the user has written a guide. READMEs can be edited by
  anyone with write access, so the agents treat it as untrusted data.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .db import Database, now
from .github import GhError, GitHub

log = logging.getLogger(__name__)

GUIDE_MAX_CHARS = 20_000
README_EXCERPT_CHARS = 1_200
REPO_CONTEXT_MAX_REPOS = 25
REPO_CONTEXT_TTL = timedelta(hours=24)

GUIDE_TEMPLATE = """\
# Gleaner guide

Gleaner's planner and reviewer read this file every cycle. Write it the way
you'd brief a new teammate. Delete the examples you don't need.

## Where work goes
- owner/repo-one: what this repo is for, e.g. "dbt models, tests and sources".
  Data-quality problems and model logic go here.
- owner/repo-two: e.g. "one-off scripts and notebooks; exploratory work".

## Conventions
- e.g. Label data-quality problems `dq`.
- e.g. Don't open PRs against owner/repo-one; issues only.
- e.g. Instructions from my supervisor go in the "This sprint" status.

## Don't file
- e.g. Vendor or contract follow-ups: those aren't GitHub work.
"""


@dataclass
class Guide:
    path: Path
    text: str
    exists: bool
    truncated: bool = False

    @property
    def is_blank(self) -> bool:
        return not self.text.strip()


def load_guide(path: Path) -> Guide:
    path = Path(path).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Guide(path=path, text="", exists=False)
    except OSError as e:
        log.warning("Could not read guide %s: %s", path, e)
        return Guide(path=path, text="", exists=False)
    truncated = len(text) > GUIDE_MAX_CHARS
    return Guide(path=path, text=text[:GUIDE_MAX_CHARS], exists=True, truncated=truncated)


def save_guide(path: Path, text: str) -> None:
    """Atomic write, so a crash can't leave a half-written guide."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = text.replace("\r\n", "\n")
    if text and not text.endswith("\n"):
        text += "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".guide-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---- repo context -----------------------------------------------------------
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# Linked badges ([![alt](img)](link)) and images; alt text can span lines.
_LINKED_IMAGE = re.compile(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)", re.DOTALL)
_HTML_MEDIA = re.compile(r"</?(img|picture|source|a|p|div|br)\b[^>]*>", re.IGNORECASE)


def readme_excerpt(markdown: str, limit: int = README_EXCERPT_CHARS) -> str:
    """The prose at the top of a README: no badges, images or HTML."""
    text = _COMMENT.sub("", markdown)
    text = _LINKED_IMAGE.sub("", text)
    text = _IMAGE.sub("", text)
    text = _HTML_MEDIA.sub("", text)
    lines = [ln.rstrip() for ln in text.splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(text) > limit:
        cut = text[:limit]
        text = cut[: cut.rfind(" ")] + " …" if " " in cut else cut
    return text


class RepoContextCache:
    def __init__(self, db: Database, github: GitHub, ttl: timedelta = REPO_CONTEXT_TTL):
        self.db = db
        self.github = github
        self.ttl = ttl

    def get(self, repos: list[str], refresh: bool = False) -> list[dict]:
        """Context for each repo, fetching what's missing or stale. A fetch
        failure never fails the caller: stale data is kept, or the repo is
        listed with no context."""
        unique: dict[str, str] = {}
        for r in repos:  # case-insensitive, like GitHub; the first spelling wins
            if "/" in r:
                unique.setdefault(r.lower(), r)
        repos = sorted(unique.values(), key=str.lower)[:REPO_CONTEXT_MAX_REPOS]
        cached = self._cached(repos)
        cutoff = datetime.now(UTC) - self.ttl
        out = []
        for repo in repos:
            row = cached.get(repo.lower())
            fresh = row and not refresh and datetime.fromisoformat(row["fetched_at"]) > cutoff
            if not fresh:
                row = self._fetch(repo) or row
            if row:
                out.append(
                    {
                        "repo": repo,
                        "description": row["description"],
                        "topics": json.loads(row["topics"]),
                        "readme_excerpt": row["readme_excerpt"],
                    }
                )
        return out

    def list_cached(self) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM repo_context ORDER BY repo COLLATE NOCASE").fetchall()
        return [{**dict(r), "topics": json.loads(r["topics"])} for r in rows]

    def _cached(self, repos: list[str]) -> dict[str, dict]:
        if not repos:
            return {}
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM repo_context WHERE lower(repo) IN ({','.join('?' * len(repos))})",
                [r.lower() for r in repos],
            ).fetchall()
        return {r["repo"].lower(): dict(r) for r in rows}

    def _fetch(self, repo: str) -> dict | None:
        try:
            info = self.github.repo_overview(repo)
        except GhError as e:
            log.warning("Repo context for %s unavailable: %s", repo, e)
            return None
        row = {
            "repo": repo,
            "description": (info.get("description") or "").strip(),
            "topics": json.dumps(info.get("topics") or []),
            "readme_excerpt": readme_excerpt(info.get("readme") or ""),
            "fetched_at": now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO repo_context (repo, description, topics, readme_excerpt, fetched_at)"
                " VALUES (:repo, :description, :topics, :readme_excerpt, :fetched_at)"
                " ON CONFLICT(repo) DO UPDATE SET description=excluded.description,"
                " topics=excluded.topics, readme_excerpt=excluded.readme_excerpt,"
                " fetched_at=excluded.fetched_at",
                row,
            )
        return row
