"""One Gleaner cycle: sync the board cache -> claim new notes -> ask the
agent for a plan (optionally with one round of item lookups) -> validate it
against guardrails -> execute (or dry-run) -> record.

``CycleRunner.run`` is safe to call from the scheduler and the "Run now"
button at the same time: only one cycle runs at once.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable

from .agents import AgentBackend, AgentError, make_backend
from .board import BoardCache, BoardSnapshot, related_items
from .config import Env, RuntimeSettings
from .db import Database
from .github import GLEANER_LABEL, BoardItem, GhError, GitHub, ProjectInfo
from .plan import PLAN_SCHEMA, Action, Plan, apply_guardrails, parse_plan
from .prompts import build_code_prompt, build_plan_prompt, footer
from .workspace import GitError, Workspace, protected_changes

log = logging.getLogger(__name__)

_NUM = re.compile(r"/(?:issues|pull)/(\d+)")
MAX_LOOKUPS = 8


def number_from_url(url: str) -> int | None:
    m = _NUM.search(url or "")
    return int(m.group(1)) if m else None


class CycleRunner:
    def __init__(
        self,
        db: Database,
        env: Env,
        github: GitHub | None = None,
        backend_factory: Callable[[RuntimeSettings], AgentBackend] = make_backend,
        workspace: Workspace | None = None,
    ):
        self.db = db
        self.env = env
        self.github = github or GitHub()
        self.backend_factory = backend_factory
        self.workspace = workspace or Workspace(env.resolved_workspace_dir, self.github)
        self.board = BoardCache(db, self.github)
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def run(self, trigger: str = "manual") -> int | None:
        """Run one cycle. Returns the cycle id, or None if nothing ran."""
        if not self._lock.acquire(blocking=False):
            log.info("Cycle already running; skipping %s trigger", trigger)
            return None
        try:
            return self._run(trigger)
        finally:
            self._lock.release()

    # ------------------------------------------------------------------
    def _run(self, trigger: str) -> int | None:
        s = self.db.runtime_settings(self.env)
        has_notes = self.db.note_counts()["new"] > 0
        if not has_notes and not s.review_board_without_notes:
            if trigger == "schedule":
                return None
            cid = self.db.start_cycle(trigger, s.agent_backend, s.dry_run)
            self.db.finish_cycle(cid, "skipped", summary="No new notes.")
            return cid

        try:
            backend = self.backend_factory(s)
        except AgentError as e:
            cid = self.db.start_cycle(trigger, s.agent_backend, s.dry_run)
            self.db.finish_cycle(cid, "error", error=str(e))
            return cid

        # Sync before claiming notes: if GitHub is unreachable, notes stay queued.
        try:
            snap = self.board.sync(s)
        except (GhError, OSError) as e:
            log.warning("Board sync failed: %s", e)
            cid = self.db.start_cycle(trigger, backend.name, s.dry_run)
            self.db.finish_cycle(cid, "error", error=f"Could not read the board: {e}"[:4000])
            return cid

        if not has_notes and (snap.first_look or not snap.changes):
            # Board-review mode is only worth a model call when the board moved.
            if snap.first_look:
                self.board.mark_planned(snap.scope, snap.seq)  # baseline for next time
            if trigger == "schedule":
                return None
            cid = self.db.start_cycle(trigger, backend.name, s.dry_run)
            self.db.finish_cycle(cid, "skipped", summary="No new notes and no board changes.")
            return cid

        cid = self.db.start_cycle(trigger, backend.name, s.dry_run)
        notes = self.db.claim_new_notes(cid)
        self.db.update_cycle(cid, note_ids=[n["id"] for n in notes])

        cost = 0.0
        try:
            allowed = set(s.repo_list) | snap.repos
            plan, data, cost = self._plan(cid, s, backend, notes, snap, allowed)
            # The planner has now seen this board state.
            self.board.mark_planned(snap.scope, snap.seq)
            apply_guardrails(
                plan,
                allowed_repos=allowed,
                max_actions=s.max_actions_per_cycle,
                max_prs=s.max_prs_per_cycle,
                allow_prs=s.allow_prs,
                can_set_status=snap.project is not None,
            )
            self.db.update_cycle(
                cid, summary=plan.summary, plan_json=json.dumps(data, indent=1), cost_usd=cost
            )
            results, extra_cost = self._execute(cid, s, plan, snap.project, snap.items, backend)
            cost += extra_cost
            self._resolve_notes(cid, notes, plan, results, s.dry_run)
        except (AgentError, GhError, GitError, OSError, ValueError) as e:
            log.exception("Cycle %s failed", cid)
            self.db.release_unhandled([n["id"] for n in notes])
            self.db.finish_cycle(cid, "error", error=str(e)[:4000], cost_usd=cost)
            return cid

        self.db.finish_cycle(cid, "ok", cost_usd=cost)
        return cid

    def _plan(
        self,
        cid: int,
        s: RuntimeSettings,
        backend: AgentBackend,
        notes: list[dict],
        snap: BoardSnapshot,
        allowed: set[str],
    ) -> tuple[Plan, dict, float]:
        """Ask for a plan. If the planner requests lookups, Gleaner fetches those
        items and asks once more; the second answer is final either way."""
        common = {
            "notes": notes,
            "snapshot": snap,
            "related": related_items(notes, snap.open_items),
            "repos": sorted(allowed),
            "statuses": snap.project.status_names if snap.project else [],
            "max_actions": s.max_actions_per_cycle,
            "max_prs": s.max_prs_per_cycle,
            "allow_prs": s.allow_prs,
        }
        note_ids = {n["id"] for n in notes}
        prompt = build_plan_prompt(**common, max_lookups=MAX_LOOKUPS if s.planner_lookups else 0)
        result = backend.plan(prompt, PLAN_SCHEMA, cwd=self.workspace.root)
        cost, chars = result.cost_usd, len(prompt)
        plan = parse_plan(result.data, note_ids)

        allowed_lower = {a.lower() for a in allowed}
        wanted = [(r, n) for r, n in plan.lookups if r.lower() in allowed_lower][:MAX_LOOKUPS]
        if s.planner_lookups and wanted:
            found = self._lookup(wanted)
            prompt = build_plan_prompt(**common, looked_up=found)
            result = backend.plan(prompt, PLAN_SCHEMA, cwd=self.workspace.root)
            cost += result.cost_usd
            chars += len(prompt)
            plan = parse_plan(result.data, note_ids)
            self.db.update_cycle(cid, lookups=len(found))
        self.db.update_cycle(cid, prompt_chars=chars)
        return plan, result.data, cost

    def _lookup(self, refs: list[tuple[str, int]]) -> list[dict]:
        found = []
        for repo, number in refs:
            try:
                found.append(self.github.item_context(repo, number))
            except GhError as e:
                found.append({"ref": f"{repo}#{number}", "error": f"could not fetch: {e}"[:300]})
        return found

    # ------------------------------------------------------------------
    def _execute(
        self,
        cid: int,
        s: RuntimeSettings,
        plan: Plan,
        project: ProjectInfo | None,
        board: list[BoardItem],
        backend: AgentBackend,
    ) -> tuple[dict[int, str], float]:
        """Run actions; returns ({action index: status}, extra cost)."""
        statuses: dict[int, str] = {}
        created: dict[int, tuple[str, int]] = {}  # action index -> (repo, issue number)
        labelled: set[str] = set()
        cost = 0.0

        # PRs go last so an issue filed in the same plan can be linked.
        order = sorted(range(len(plan.actions)), key=lambda i: plan.actions[i].type == "open_pr")
        for i in order:
            a = plan.actions[i]
            aid = self.db.add_action(
                cid,
                a.type,
                repo=a.repo,
                issue_number=a.issue_number,
                title=a.title,
                body=a.body or a.pr_instructions,
                rationale=a.rationale,
                note_ids=a.note_ids,
            )
            if a.rejected:
                self.db.update_action(aid, status="skipped", detail=a.rejected)
                statuses[i] = "skipped"
                continue
            if a.type == "open_pr" and not a.issue_number:
                a.issue_number = _linked_issue(plan, i, created)
                if a.issue_number:
                    self.db.update_action(aid, issue_number=a.issue_number)
            if s.dry_run:
                self.db.update_action(aid, status="dry_run", detail="Dry run: nothing sent to GitHub.")
                statuses[i] = "dry_run"
                continue
            try:
                url, detail, extra = self._do(cid, a, s, project, board, backend, labelled)
                cost += extra
                if a.type == "create_issue" and (n := number_from_url(url)):
                    created[i] = (a.repo, n)
                self.db.update_action(aid, status="done", url=url, detail=detail)
                statuses[i] = "done"
            except (AgentError, GhError, GitError, OSError) as e:
                log.warning("Action %s (%s) failed: %s", aid, a.type, e)
                self.db.update_action(aid, status="failed", detail=str(e)[:4000])
                statuses[i] = "failed"
        return statuses, cost

    def _do(
        self,
        cid: int,
        a: Action,
        s: RuntimeSettings,
        project: ProjectInfo | None,
        board: list[BoardItem],
        backend: AgentBackend,
        labelled: set[str],
    ) -> tuple[str, str, float]:
        gh = self.github
        if a.type == "create_issue":
            labels = self._labels(a.repo, a.labels, labelled)
            body = a.body + footer(a.note_ids, cid)
            try:
                url = gh.issue_create(a.repo, a.title, body, labels)
            except GhError as e:
                if "label" not in str(e).lower():
                    raise
                # A label the agent suggested doesn't exist: keep only ours.
                url = gh.issue_create(a.repo, a.title, body, [lb for lb in labels if lb == GLEANER_LABEL])
            detail = self._add_to_board(s, project, url, a.status)
            return url, detail, 0.0

        if a.type == "comment":
            url = gh.issue_comment(a.repo, int(a.issue_number), a.body + footer(a.note_ids, cid))
            return url, "", 0.0

        if a.type == "set_status":
            assert project is not None
            item = next(
                (b for b in board if b.repo.lower() == a.repo.lower() and b.number == a.issue_number),
                None,
            )
            if item and item.item_id:
                item_id, url = item.item_id, item.url
            else:
                url = f"https://github.com/{a.repo}/issues/{a.issue_number}"
                item_id = gh.project_item_add(s.project_owner, s.project_number, url)
            gh.project_item_set_status(project, item_id, a.status)
            return url, f"Status -> {a.status}", 0.0

        if a.type == "open_pr":
            return self._open_pr(cid, a, s, project, backend)

        raise ValueError(f"unhandled action {a.type}")

    def _labels(self, repo: str, suggested: list[str], labelled: set[str]) -> list[str]:
        labels = [lb for lb in dict.fromkeys(suggested) if lb and lb != GLEANER_LABEL]
        if repo not in labelled:
            try:
                self.github.ensure_label(repo)
                labelled.add(repo)
            except GhError:
                return labels
        return [GLEANER_LABEL, *labels]

    def _add_to_board(self, s: RuntimeSettings, project: ProjectInfo | None, url: str, status: str) -> str:
        if not project:
            return ""
        try:
            item_id = self.github.project_item_add(s.project_owner, s.project_number, url)
            if status:
                self.github.project_item_set_status(project, item_id, status)
                return f"Added to board ({status})"
            return "Added to board"
        except GhError as e:
            hint = " - run `gh auth refresh -s project`" if "scope" in str(e).lower() else ""
            return f"Created, but could not add to board: {e}{hint}"

    def _open_pr(
        self,
        cid: int,
        a: Action,
        s: RuntimeSettings,
        project: ProjectInfo | None,
        backend: AgentBackend,
    ) -> tuple[str, str, float]:
        gh = self.github
        issue = gh.issue_context(a.repo, a.issue_number) if a.issue_number else None
        wt = self.workspace.create_worktree(a.repo, a.title)
        pushed = False
        try:
            prompt = build_code_prompt(a.repo, wt.branch, wt.base, a.title, a.pr_instructions, issue)
            result = backend.code(prompt, wt.path)
            files = self.workspace.changed_files(wt)
            if not result.ready:
                raise AgentError(f"Coding agent declined to propose the change: {result.summary[:1500]}")
            if not files:
                raise AgentError("Coding agent made no changes.")
            if bad := protected_changes(files):
                raise AgentError(f"Refusing to push changes to protected paths: {', '.join(bad)}")

            refs = f"\n\nRefs #{a.issue_number}" if a.issue_number else ""
            self.workspace.commit_and_push(wt, f"{a.title}{refs}")
            pushed = True
            body = (a.body + "\n\n" if a.body else "") + result.summary
            if result.testing:
                body += f"\n\n### Testing\n{result.testing}"
            body += refs + footer(a.note_ids, cid)
            url = gh.pr_create(a.repo, wt.branch, wt.base, a.title, body, cwd=wt.path, draft=True)
            detail = f"Draft PR from {wt.branch}; {len(files)} file(s) changed."
            board_note = self._add_to_board(s, project, url, "")
            if board_note:
                detail += f" {board_note}"
            return url, detail, result.cost_usd
        finally:
            self.workspace.remove_worktree(wt, delete_branch=True)
            if not pushed:
                log.info("PR task for %s abandoned; branch %s discarded", a.repo, wt.branch)

    # ------------------------------------------------------------------
    def _resolve_notes(
        self,
        cid: int,
        notes: list[dict],
        plan: Plan,
        results: dict[int, str],
        dry_run: bool,
    ) -> None:
        prefix = "Dry run - " if dry_run else ""
        outcomes = {o.note_id: o for o in plan.outcomes}
        unhandled: list[int] = []
        for n in notes:
            nid = n["id"]
            o = outcomes.get(nid)
            cited = [i for i, a in enumerate(plan.actions) if nid in a.note_ids]
            ok = [i for i in cited if results.get(i) in ("done", "dry_run")]
            if o is None:
                unhandled.append(nid)
            elif o.outcome == "needs_clarification":
                self.db.set_note_status(nid, "clarify", o.message)
            elif o.outcome == "no_action":
                self.db.set_note_status(nid, "skipped", prefix + o.message)
            elif ok:
                self.db.set_note_status(nid, "done", prefix + o.message)
            elif cited:
                reasons = "; ".join(
                    plan.actions[i].rejected or f"{plan.actions[i].type} {results.get(i, 'failed')}"
                    for i in cited
                )
                self.db.set_note_status(nid, "error", f"Planned actions did not run: {reasons}")
            else:
                unhandled.append(nid)
        if unhandled:
            self.db.release_unhandled(unhandled)


def _linked_issue(plan: Plan, pr_index: int, created: dict[int, tuple[str, int]]) -> int | None:
    pr = plan.actions[pr_index]
    for i, (repo, number) in created.items():
        other = plan.actions[i]
        if repo.lower() == pr.repo.lower() and set(other.note_ids) & set(pr.note_ids):
            return number
    return None
