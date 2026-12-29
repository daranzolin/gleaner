"""SQLite persistence. One connection per unit of work; WAL so the web app and
the background cycle can read and write concurrently."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Env, RuntimeSettings

NOTE_KINDS = ("todo", "thought", "instruction")
NOTE_STATUSES = ("new", "processing", "pending", "done", "clarify", "skipped", "error")
# pending = in a plan that's waiting for the user's approval

# Cycle lifecycle: planning -> reviewing -> awaiting_approval -> executing -> ok
# (or error / rejected / skipped). "running" is the pre-approval name for planning.
CYCLE_ACTIVE = ("running", "planning", "reviewing", "executing")
MAX_ATTEMPTS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'todo',
    source TEXT NOT NULL DEFAULT '',
    repo_hint TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    agent_message TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_cycle_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_status ON notes(status);

CREATE TABLE IF NOT EXISTS cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT NOT NULL,
    backend TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    dry_run INTEGER NOT NULL DEFAULT 0,
    note_ids TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    plan_json TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    lookups INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL REFERENCES cycles(id),
    kind TEXT NOT NULL,
    repo TEXT NOT NULL DEFAULT '',
    issue_number INTEGER,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    note_ids TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'planned',
    url TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_cycle ON actions(cycle_id);

-- Local copy of the board, so each cycle can tell what changed and send the
-- planner a compact index instead of every item in full.
CREATE TABLE IF NOT EXISTS board_items (
    scope TEXT NOT NULL,          -- "project:owner/N" or "repos:a/b,c/d"
    item_key TEXT NOT NULL,       -- board item id, or repo#number
    item_id TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    number INTEGER,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    labels TEXT NOT NULL DEFAULT '[]',
    body TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    changed_at TEXT NOT NULL,     -- for display; comparisons use the seq columns
    changed_seq INTEGER NOT NULL, -- sync number at which it was added or last changed
    changed_fields TEXT NOT NULL DEFAULT '[]',
    last_seen_at TEXT NOT NULL,
    removed_seq INTEGER,          -- sync number at which it left the board
    PRIMARY KEY (scope, item_key)
);

CREATE TABLE IF NOT EXISTS board_meta (
    scope TEXT PRIMARY KEY,
    sync_seq INTEGER NOT NULL DEFAULT 0,     -- increments on every successful fetch
    synced_at TEXT,
    planned_seq INTEGER NOT NULL DEFAULT 0,  -- the sync the planner last saw (0 = never)
    item_count INTEGER NOT NULL DEFAULT 0
);

-- What each repo is for, from GitHub (description, topics, README opening).
CREATE TABLE IF NOT EXISTS repo_context (
    repo TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    topics TEXT NOT NULL DEFAULT '[]',
    readme_excerpt TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            _migrate(conn)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---- notes -----------------------------------------------------------
    def add_note(self, body: str, kind: str = "todo", source: str = "", repo_hint: str = "") -> int:
        body = body.strip()
        if not body:
            raise ValueError("Note body is empty")
        if kind not in NOTE_KINDS:
            raise ValueError(f"Unknown note kind: {kind}")
        ts = now()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO notes (body, kind, source, repo_hint, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (body, kind, source.strip(), repo_hint.strip(), ts, ts),
            )
            return int(cur.lastrowid)

    def get_note(self, note_id: int) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            return dict(row) if row else None

    def list_notes(self, status: str | None = None, limit: int = 500) -> list[dict]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM notes WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)
                )
            else:
                rows = conn.execute("SELECT * FROM notes ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    def note_counts(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM notes GROUP BY status")
            counts = {s: 0 for s in NOTE_STATUSES}
            counts.update({r["status"]: r["n"] for r in rows})
            return counts

    def claim_new_notes(self, cycle_id: int, limit: int = 50) -> list[dict]:
        """Atomically move up to ``limit`` new notes to ``processing``."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM notes WHERE status = 'new' ORDER BY id LIMIT ?", (limit,)
                )
            ]
            ids = [r["id"] for r in rows]
            if ids:
                conn.execute(
                    f"UPDATE notes SET status='processing', attempts=attempts+1, last_cycle_id=?,"
                    f" updated_at=? WHERE id IN ({','.join('?' * len(ids))})",
                    (cycle_id, now(), *ids),
                )
            return rows

    def set_note_status(self, note_id: int, status: str, message: str | None = None) -> None:
        if status not in NOTE_STATUSES:
            raise ValueError(f"Unknown status {status}")
        with self.connect() as conn:
            if message is None:
                conn.execute("UPDATE notes SET status=?, updated_at=? WHERE id=?", (status, now(), note_id))
            else:
                conn.execute(
                    "UPDATE notes SET status=?, agent_message=?, updated_at=? WHERE id=?",
                    (status, message, now(), note_id),
                )

    def release_unhandled(self, note_ids: list[int]) -> None:
        """Return notes the agent did not address to the queue, or give up after
        MAX_ATTEMPTS so a confusing note can't burn cycles forever."""
        with self.connect() as conn:
            for nid in note_ids:
                row = conn.execute("SELECT attempts FROM notes WHERE id=?", (nid,)).fetchone()
                if row is None:
                    continue
                if row["attempts"] >= MAX_ATTEMPTS:
                    conn.execute(
                        "UPDATE notes SET status='error', agent_message=?, updated_at=? WHERE id=?",
                        (f"Gave up after {row['attempts']} attempts.", now(), nid),
                    )
                else:
                    conn.execute("UPDATE notes SET status='new', updated_at=? WHERE id=?", (now(), nid))

    def append_clarification(self, note_id: int, text: str) -> None:
        note = self.get_note(note_id)
        if not note:
            raise KeyError(note_id)
        body = f"{note['body']}\n\nClarification: {text.strip()}"
        with self.connect() as conn:
            conn.execute(
                "UPDATE notes SET body=?, status='new', attempts=0, agent_message='', updated_at=?"
                " WHERE id=?",
                (body, now(), note_id),
            )

    def requeue_note(self, note_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE notes SET status='new', attempts=0, agent_message='', updated_at=? WHERE id=?",
                (now(), note_id),
            )

    def requeue_dry_run(self) -> int:
        """Send every note last handled by a dry-run cycle back to the queue."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE notes SET status='new', attempts=0, agent_message='', updated_at=?"
                " WHERE status != 'new' AND last_cycle_id IN (SELECT id FROM cycles WHERE dry_run=1)",
                (now(),),
            )
            return cur.rowcount

    def update_note(self, note_id: int, body: str, kind: str, source: str, repo_hint: str) -> None:
        if kind not in NOTE_KINDS:
            raise ValueError(f"Unknown note kind: {kind}")
        with self.connect() as conn:
            conn.execute(
                "UPDATE notes SET body=?, kind=?, source=?, repo_hint=?, updated_at=? WHERE id=?",
                (body.strip(), kind, source.strip(), repo_hint.strip(), now(), note_id),
            )

    def delete_note(self, note_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM notes WHERE id=?", (note_id,))

    def reset_stuck(self) -> int:
        """Recover from a crash or restart. Plans awaiting approval survive;
        cycles that were mid-flight are marked as interrupted."""
        ts = now()
        with self.connect() as conn:
            executing = [r["id"] for r in conn.execute("SELECT id FROM cycles WHERE status='executing'")]
            for cid in executing:
                # Some actions may already have run: don't silently re-plan.
                conn.execute(
                    "UPDATE notes SET status='error', agent_message=?, updated_at=?"
                    " WHERE status='pending' AND last_cycle_id=?",
                    (f"Interrupted while carrying out cycle {cid}; check Activity for what ran.", ts, cid),
                )
            conn.execute(
                "UPDATE cycles SET status='error', error='Interrupted (Gleaner restarted)',"
                f" finished_at=? WHERE status IN ({','.join('?' * len(CYCLE_ACTIVE))})",
                (ts, *CYCLE_ACTIVE),
            )
            cur = conn.execute(
                "UPDATE notes SET status='new', updated_at=? WHERE status='processing'"
                " OR (status='pending' AND last_cycle_id NOT IN"
                "     (SELECT id FROM cycles WHERE status='awaiting_approval'))",
                (ts,),
            )
            return cur.rowcount

    def pending_cycle(self) -> dict | None:
        """The plan waiting for the user's decision, if any."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM cycles WHERE status='awaiting_approval' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def active_cycle(self) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT * FROM cycles WHERE status IN ({','.join('?' * len(CYCLE_ACTIVE))})"
                " ORDER BY id DESC LIMIT 1",
                CYCLE_ACTIVE,
            ).fetchone()
            return dict(row) if row else None

    def cycle_notes(self, cycle_id: int, status: str = "pending") -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM notes WHERE last_cycle_id=? AND status=? ORDER BY id", (cycle_id, status)
            )
            return [dict(r) for r in rows]

    def set_notes_status(self, note_ids: list[int], status: str, message: str | None = None) -> None:
        for nid in note_ids:
            self.set_note_status(nid, status, message)

    # ---- cycles & actions -----------------------------------------------
    def start_cycle(self, trigger: str, backend: str, dry_run: bool) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO cycles (trigger, backend, dry_run, started_at) VALUES (?, ?, ?, ?)",
                (trigger, backend, int(dry_run), now()),
            )
            return int(cur.lastrowid)

    def update_cycle(self, cycle_id: int, **cols: Any) -> None:
        if not cols:
            return
        for k, v in list(cols.items()):
            if isinstance(v, (list, dict)):
                cols[k] = json.dumps(v)
        assignments = ", ".join(f"{k}=?" for k in cols)
        with self.connect() as conn:
            conn.execute(f"UPDATE cycles SET {assignments} WHERE id=?", (*cols.values(), cycle_id))

    def finish_cycle(self, cycle_id: int, status: str, **cols: Any) -> None:
        self.update_cycle(cycle_id, status=status, finished_at=now(), **cols)

    def list_cycles(self, limit: int = 50) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM cycles ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    def get_cycle(self, cycle_id: int) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cycles WHERE id=?", (cycle_id,)).fetchone()
            return dict(row) if row else None

    def add_action(self, cycle_id: int, kind: str, **cols: Any) -> int:
        cols.setdefault("note_ids", [])
        cols["note_ids"] = json.dumps(cols["note_ids"])
        cols["created_at"] = now()
        names = ["cycle_id", "kind", *cols.keys()]
        with self.connect() as conn:
            cur = conn.execute(
                f"INSERT INTO actions ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                (cycle_id, kind, *cols.values()),
            )
            return int(cur.lastrowid)

    def update_action(self, action_id: int, **cols: Any) -> None:
        assignments = ", ".join(f"{k}=?" for k in cols)
        with self.connect() as conn:
            conn.execute(f"UPDATE actions SET {assignments} WHERE id=?", (*cols.values(), action_id))

    def actions_for_cycle(self, cycle_id: int) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM actions WHERE cycle_id=? ORDER BY id", (cycle_id,))
            return [_decode_action(r) for r in rows]

    def actions_for_notes(self, note_ids: list[int]) -> dict[int, list[dict]]:
        """Map note id -> actions that cite it."""
        out: dict[int, list[dict]] = {nid: [] for nid in note_ids}
        if not note_ids:
            return out
        wanted = set(note_ids)
        with self.connect() as conn:
            # note_ids is a JSON array; filter in Python (small tables, personal tool).
            for r in conn.execute(
                "SELECT * FROM actions WHERE status != 'superseded' ORDER BY id DESC LIMIT 5000"
            ):
                a = _decode_action(r)
                for nid in a["note_ids"]:
                    if nid in wanted:
                        out[nid].append(a)
        return out

    # ---- settings --------------------------------------------------------
    def stored_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}

    def save_settings(self, values: dict[str, Any]) -> None:
        allowed = set(RuntimeSettings.keys())
        with self.connect() as conn:
            for k, v in values.items():
                if k not in allowed:
                    continue
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, str(v)),
                )

    def runtime_settings(self, env: Env) -> RuntimeSettings:
        return RuntimeSettings.from_sources(env, self.stored_settings())


# Columns added after the first release: (table, column, definition).
_ADDED_COLUMNS = [
    ("cycles", "prompt_chars", "INTEGER NOT NULL DEFAULT 0"),
    ("cycles", "lookups", "INTEGER NOT NULL DEFAULT 0"),
    # Reviewer + approval
    ("cycles", "review_json", "TEXT NOT NULL DEFAULT ''"),
    ("cycles", "outcomes_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("cycles", "revision", "INTEGER NOT NULL DEFAULT 0"),
    ("cycles", "feedback", "TEXT NOT NULL DEFAULT ''"),
    ("cycles", "decided_at", "TEXT"),
    ("actions", "payload", "TEXT NOT NULL DEFAULT '{}'"),  # full Action, for deferred execution
    ("actions", "review_verdict", "TEXT NOT NULL DEFAULT ''"),
    ("actions", "review_note", "TEXT NOT NULL DEFAULT ''"),
    ("actions", "suggested_title", "TEXT NOT NULL DEFAULT ''"),
    ("actions", "suggested_body", "TEXT NOT NULL DEFAULT ''"),
    ("actions", "edited", "INTEGER NOT NULL DEFAULT 0"),
    ("actions", "revision", "INTEGER NOT NULL DEFAULT 0"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, definition in _ADDED_COLUMNS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _decode_action(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["note_ids"] = json.loads(d.get("note_ids") or "[]")
    if "payload" in d:
        d["payload"] = json.loads(d.get("payload") or "{}")
    return d
