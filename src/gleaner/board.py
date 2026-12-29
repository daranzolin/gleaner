"""Local cache of the GitHub board.

GitHub Projects has no "changed since" query, so each sync still fetches the
whole board (one ``gh`` call, ~1 API request per 100 items - free and well
under rate limits). What the cache saves is *model* tokens: it records what
changed since the planner last looked, so the planning prompt can carry a
compact one-line index of every open item plus full detail only for items
that changed or look related to the new notes.

Change tracking uses a per-scope sync counter rather than timestamps, so two
syncs in the same second can't hide a change.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from .config import RuntimeSettings
from .db import Database, now
from .github import GLEANER_LABEL, BoardItem, GitHub, ProjectInfo

TRACKED_FIELDS = ("title", "status", "labels", "body", "type")


@dataclass
class Change:
    item: BoardItem
    kind: str  # "added" | "changed" | "left_board"
    fields: list[str] = field(default_factory=list)

    @property
    def by_gleaner(self) -> bool:
        return GLEANER_LABEL in self.item.labels


@dataclass
class BoardSnapshot:
    scope: str
    seq: int
    items: list[BoardItem]  # everything fetched, Done items included
    changes: list[Change]  # since the planner last looked (empty on first look)
    first_look: bool  # the planner has never seen this board
    project: ProjectInfo | None = None

    @property
    def open_items(self) -> list[BoardItem]:
        return [i for i in self.items if not i.is_done]

    @property
    def repos(self) -> set[str]:
        return {i.repo for i in self.items if i.repo}


def scope_for(s: RuntimeSettings) -> str:
    if s.project_configured:
        return f"project:{s.project_owner}/{s.project_number}"
    return "repos:" + ",".join(sorted(r.lower() for r in s.repo_list))


class BoardCache:
    def __init__(self, db: Database, github: GitHub):
        self.db = db
        self.github = github

    # ---- fetch + diff ---------------------------------------------------
    def fetch(self, s: RuntimeSettings) -> tuple[ProjectInfo | None, list[BoardItem]]:
        if s.project_configured:
            project = self.github.project_info(s.project_owner, s.project_number)
            items = self.github.project_items(s.project_owner, s.project_number, include_done=True)
            return project, items
        items: list[BoardItem] = []
        for repo in s.repo_list:
            items.extend(self.github.repo_issues(repo))
        return None, items

    def sync(self, s: RuntimeSettings) -> BoardSnapshot:
        """Fetch the board, record what changed, and return a snapshot whose
        ``changes`` are relative to what the planner last saw."""
        project, items = self.fetch(s)
        scope = scope_for(s)
        seq, planned_seq = self.record(scope, items)
        return BoardSnapshot(
            scope=scope,
            seq=seq,
            items=items,
            changes=self.changes_since(scope, planned_seq),
            first_look=planned_seq == 0,
            project=project,
        )

    def record(self, scope: str, items: list[BoardItem]) -> tuple[int, int]:
        """Upsert fetched items into the cache. Returns (this sync's seq,
        the seq the planner last saw)."""
        ts = now()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO board_meta (scope) VALUES (?)", (scope,))
            meta = conn.execute(
                "SELECT sync_seq, planned_seq FROM board_meta WHERE scope=?", (scope,)
            ).fetchone()
            seq, planned_seq = meta["sync_seq"] + 1, meta["planned_seq"]
            existing = {
                r["item_key"]: dict(r)
                for r in conn.execute("SELECT * FROM board_items WHERE scope=?", (scope,))
            }
            seen: set[str] = set()
            for item in items:
                key = item.key
                if key in seen:  # gh can repeat an item across pages
                    continue
                seen.add(key)
                h = item.content_hash()
                old = existing.get(key)
                if old is None:
                    self._insert(conn, scope, item, h, seq, ts)
                    continue
                returned = old["removed_seq"] is not None
                if h == old["content_hash"] and not returned:
                    conn.execute(
                        "UPDATE board_items SET last_seen_at=? WHERE scope=? AND item_key=?",
                        (ts, scope, key),
                    )
                    continue
                fields = ["added"] if returned else _changed_fields(old, item)
                if old["changed_seq"] > planned_seq:  # earlier change the planner hasn't seen
                    fields = _merge(json.loads(old["changed_fields"]), fields)
                conn.execute(
                    "UPDATE board_items SET item_id=?, type=?, repo=?, number=?, title=?, status=?,"
                    " url=?, labels=?, body=?, content_hash=?, changed_at=?, changed_seq=?,"
                    " changed_fields=?, last_seen_at=?, removed_seq=NULL"
                    " WHERE scope=? AND item_key=?",
                    (*_row(item), h, ts, seq, json.dumps(fields), ts, scope, key),
                )
            gone = [k for k, r in existing.items() if k not in seen and r["removed_seq"] is None]
            for key in gone:
                conn.execute(
                    "UPDATE board_items SET removed_seq=? WHERE scope=? AND item_key=?", (seq, scope, key)
                )
            conn.execute(
                "UPDATE board_meta SET sync_seq=?, synced_at=?, item_count=? WHERE scope=?",
                (seq, ts, len(seen), scope),
            )
        return seq, planned_seq

    @staticmethod
    def _insert(conn, scope: str, item: BoardItem, h: str, seq: int, ts: str) -> None:
        conn.execute(
            "INSERT INTO board_items (item_id, type, repo, number, title, status, url, labels, body,"
            " content_hash, scope, item_key, first_seen_at, changed_at, changed_seq, changed_fields,"
            " last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*_row(item), h, scope, item.key, ts, ts, seq, json.dumps(["added"]), ts),
        )

    def changes_since(self, scope: str, planned_seq: int) -> list[Change]:
        if planned_seq == 0:
            return []  # first look: no baseline to compare against
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM board_items WHERE scope=? AND"
                " ((removed_seq IS NULL AND changed_seq > ?) OR removed_seq > ?)"
                " ORDER BY changed_seq DESC, item_key",
                (scope, planned_seq, planned_seq),
            ).fetchall()
        out = []
        for r in rows:
            item = _item(r)
            if r["removed_seq"] is not None:
                out.append(Change(item, "left_board"))
                continue
            fields = json.loads(r["changed_fields"])
            kind = "added" if "added" in fields else "changed"
            out.append(Change(item, kind, [f for f in fields if f != "added"]))
        return out

    def mark_planned(self, scope: str, seq: int) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE board_meta SET planned_seq=? WHERE scope=?", (seq, scope))

    def repos(self, scope: str) -> list[str]:
        """Repos with items on the cached board."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT repo FROM board_items WHERE scope=? AND removed_seq IS NULL AND repo != ''",
                (scope,),
            ).fetchall()
        return sorted((r["repo"] for r in rows), key=str.lower)

    def stats(self, scope: str) -> dict:
        with self.db.connect() as conn:
            meta = conn.execute("SELECT * FROM board_meta WHERE scope=?", (scope,)).fetchone()
            if not meta:
                return {"synced_at": None, "total": 0, "open": 0, "pending_changes": 0}
            rows = conn.execute(
                "SELECT status FROM board_items WHERE scope=? AND removed_seq IS NULL", (scope,)
            ).fetchall()
            pending = conn.execute(
                "SELECT COUNT(*) FROM board_items WHERE scope=? AND"
                " ((removed_seq IS NULL AND changed_seq > ?) OR removed_seq > ?)",
                (scope, meta["planned_seq"], meta["planned_seq"]),
            ).fetchone()[0]
        open_ = sum(1 for r in rows if not BoardItem("", "", "", status=r["status"]).is_done)
        return {
            "synced_at": meta["synced_at"],
            "total": len(rows),
            "open": open_,
            "pending_changes": pending if meta["planned_seq"] else 0,
        }


# ---- relevance ----------------------------------------------------------
_WORD = re.compile(r"[a-z0-9][a-z0-9_\-]{2,}")
_REF = re.compile(r"(?:\b([\w.-]+/[\w.-]+))?#(\d+)\b")
_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)")
# A word list reads better as text than as a literal.
_STOP = set(
    """the and for with that this from have has had was were are not but you your our their
    about into onto over under then than they them there here what when where which while who
    will would should could can may might must also just like make made need needs want wants
    some any all each more most less very really maybe think thought todo please thing things
    get got set use used using add added new old one two out off per via its it's let lets
    yesterday today tomorrow week meeting standup sync follow followup up done""".split()  # noqa: SIM905
)


def _words(text: str) -> set[str]:
    out = set()
    for w in _WORD.findall(text.lower()):
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w not in _STOP:
            out.add(w)
    return out


def note_refs(text: str) -> set[tuple[str, int]]:
    """Explicit references in a note: 'owner/repo#12', '#12', or an issue/PR URL.
    A bare '#12' comes back with an empty repo."""
    refs = {(m.group(1) or "", int(m.group(2))) for m in _REF.finditer(text)}
    refs |= {(m.group(1), int(m.group(2))) for m in _URL.finditer(text)}
    return {(r.lower(), n) for r, n in refs}


def related_items(
    notes: list[dict],
    items: list[BoardItem],
    per_note: int = 4,
    limit: int = 15,
    min_score: float = 3.0,
) -> list[BoardItem]:
    """Board items that look related to the notes: explicit references first,
    then words shared with the title or body, weighted so terms that appear
    all over the board count for little."""
    if not notes or not items:
        return []
    docs = [(_words(i.title), _words(i.body[:3000])) for i in items]
    df: Counter[str] = Counter()
    for title_w, body_w in docs:
        df.update(title_w | body_w)
    n = len(items)

    def idf(w: str) -> float:
        return math.log(1 + n / df[w]) if df[w] else 0.0

    best: dict[str, float] = {}
    for note in notes:
        text = f"{note.get('body', '')} {note.get('repo_hint', '')}"
        refs = note_refs(text)
        words = _words(note.get("body", ""))
        hint = (note.get("repo_hint") or "").lower()
        scored = []
        for item, (title_w, body_w) in zip(items, docs, strict=True):
            score = 0.0
            for repo, num in refs:
                if item.number == num and (not repo or repo == item.repo.lower()):
                    score += 100 if repo or not hint or hint == item.repo.lower() else 50
            score += sum(2 * idf(w) for w in words & title_w)
            score += sum(idf(w) for w in (words & body_w) - title_w)
            if score and hint and hint == item.repo.lower():
                score += 1
            if score >= min_score:
                scored.append((score, item.key))
        for score, key in sorted(scored, reverse=True)[:per_note]:
            best[key] = max(best.get(key, 0.0), score)
    by_key = {i.key: i for i in items}
    ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [by_key[k] for k, _ in ranked]


# ---- helpers ------------------------------------------------------------
def _row(item: BoardItem) -> tuple:
    return (
        item.item_id,
        item.type,
        item.repo,
        item.number,
        item.title,
        item.status,
        item.url,
        json.dumps(sorted(item.labels)),
        item.body,
    )


def _item(r) -> BoardItem:
    return BoardItem(
        item_id=r["item_id"],
        type=r["type"],
        title=r["title"],
        status=r["status"],
        repo=r["repo"],
        number=r["number"],
        url=r["url"],
        body=r["body"],
        labels=json.loads(r["labels"]),
    )


def _changed_fields(old: dict, item: BoardItem) -> list[str]:
    new = {
        "title": item.title,
        "status": item.status,
        "labels": json.dumps(sorted(item.labels)),
        "body": item.body,
        "type": item.type,
    }
    return [f for f in TRACKED_FIELDS if str(old.get(f) or "") != str(new[f] or "")] or ["other"]


def _merge(a: list[str], b: list[str]) -> list[str]:
    return list(dict.fromkeys([*a, *b]))
