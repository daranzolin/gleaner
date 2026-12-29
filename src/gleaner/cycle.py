"""One Gleaner cycle.

    sync board -> claim notes -> plan (+ optional lookup pass) -> guardrails
      -> review -> awaiting_approval -> [user: approve / revise / discard]
      -> execute approved actions -> resolve notes

Every entry point (``run``, ``approve``, ``revise``, ``discard``) takes the same
lock, so the scheduler and the UI never act on the board at the same time.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass

from .agents import AgentBackend, AgentError, make_backend
from .board import BoardCache, BoardSnapshot, related_items
from .config import Env, RuntimeSettings
from .db import Database, now
from .github import GLEANER_LABEL, BoardItem, GhError, GitHub, ProjectInfo
from .guide import RepoContextCache, load_guide
from .plan import PLAN_SCHEMA, Action, Plan, apply_guardrails, parse_plan, shape_problem
from .prompts import (
    build_code_prompt,
    build_diff_review_prompt,
    build_plan_prompt,
    build_review_prompt,
    footer,
)
from .review import DIFF_REVIEW_SCHEMA, REVIEW_SCHEMA, parse_diff_review, parse_review, review_from_json
from .workspace import GitError, Workspace, protected_changes

log = logging.getLogger(__name__)

_NUM = re.compile(r"/(?:issues|pull)/(\d+)")
MAX_LOOKUPS = 8
APPROVAL_MODES = ("always", "auto_when_clean", "never")
EXPECTED = (AgentError, GhError, GitError, OSError, ValueError)


def number_from_url(url: str) -> int | None:
    m = _NUM.search(url or "")
    return int(m.group(1)) if m else None


@dataclass
class Decision:
    """The user's call on one proposed action. ``None`` fields mean "as proposed"."""

    approve: bool
    title: str | None = None
    body: str | None = None
    pr_instructions: str | None = None


@dataclass
class PlanRun:
    plan: Plan
    data: dict
    cost: float
    related: list[BoardItem]
    looked_up: list[dict] | None
    guide: str = ""
    repo_context: list[dict] | None = None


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
        self.repo_context = RepoContextCache(db, self.github)
        self._lock = threading.Lock()

    def guide_text(self) -> str:
        return load_guide(self.env.resolved_guide_path).text

    def _context(self, s: RuntimeSettings, allowed: set[str]) -> tuple[str, list[dict]]:
        """The user's guide and per-repo context for this cycle. Neither can
        fail a cycle: a missing guide is empty, an unreachable repo is skipped."""
        repo_ctx = self.repo_context.get(sorted(allowed)) if s.repo_context_enabled else []
        return self.guide_text(), repo_ctx

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def _exclusive(self, fn, *args):
        if not self._lock.acquire(blocking=False):
            log.info("Gleaner is busy; skipping %s", fn.__name__)
            return None
        try:
            return fn(*args)
        finally:
            self._lock.release()

    # ---- public entry points ----------------------------------------------
    def run(self, trigger: str = "manual") -> int | None:
        """Plan and review a cycle. Returns the cycle id, or None if nothing ran."""
        return self._exclusive(self._run, trigger)

    def approve(self, cycle_id: int, decisions: dict[int, Decision]) -> bool | None:
        """Carry out the approved actions of a pending plan. Actions missing
        from ``decisions`` are declined."""
        return self._exclusive(self._approve, cycle_id, decisions)

    def revise(self, cycle_id: int, feedback: str) -> bool | None:
        """Re-plan the same notes with the user's feedback; the new plan replaces the old."""
        return self._exclusive(self._revise, cycle_id, feedback)

    def discard(self, cycle_id: int) -> bool | None:
        return self._exclusive(self._discard, cycle_id)

    # ---- planning ---------------------------------------------------------
    def _run(self, trigger: str) -> int | None:
        s = self.db.runtime_settings(self.env)
        if self.db.pending_cycle():
            if trigger == "schedule":
                return None
            cid = self.db.start_cycle(trigger, s.agent_backend, s.dry_run)
            self.db.finish_cycle(cid, "skipped", summary="A plan is waiting for your decision.")
            return cid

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
        self.db.update_cycle(cid, status="planning")
        notes = self.db.claim_new_notes(cid)
        self.db.update_cycle(cid, note_ids=[n["id"] for n in notes])

        cost = 0.0
        try:
            allowed = set(s.repo_list) | snap.repos
            run = self._plan(cid, s, backend, notes, snap, allowed)
            cost = run.cost
            self.board.mark_planned(snap.scope, snap.seq)  # the planner has seen this state
            self._guard(s, run.plan, allowed, snap)
            self._propose(cid, s, backend, notes, snap, allowed, run, revision=0, base_cost=0.0)
        except EXPECTED as e:
            log.exception("Cycle %s failed", cid)
            self.db.release_unhandled([n["id"] for n in notes])
            self.db.finish_cycle(cid, "error", error=str(e)[:4000], cost_usd=cost)
            return cid

        self._after_proposal(cid, s, backend, snap)
        return cid

    def _guard(self, s: RuntimeSettings, plan: Plan, allowed: set[str], snap: BoardSnapshot) -> None:
        apply_guardrails(
            plan,
            allowed_repos=allowed,
            max_actions=s.max_actions_per_cycle,
            max_prs=s.max_prs_per_cycle,
            allow_prs=s.allow_prs,
            can_set_status=snap.project is not None,
        )

    def _plan(
        self,
        cid: int,
        s: RuntimeSettings,
        backend: AgentBackend,
        notes: list[dict],
        snap: BoardSnapshot,
        allowed: set[str],
        revision: dict | None = None,
    ) -> PlanRun:
        """Ask for a plan. If the planner requests lookups, Gleaner fetches those
        items and asks once more; the second answer is final either way."""
        related = related_items(notes, snap.open_items)
        guide, repo_ctx = self._context(s, allowed)
        common = {
            "notes": notes,
            "snapshot": snap,
            "related": related,
            "repos": sorted(allowed),
            "statuses": snap.project.status_names if snap.project else [],
            "max_actions": s.max_actions_per_cycle,
            "max_prs": s.max_prs_per_cycle,
            "allow_prs": s.allow_prs,
            "revision": revision,
            "guide": guide,
            "repo_context": repo_ctx,
        }
        note_ids = {n["id"] for n in notes}
        prompt = build_plan_prompt(**common, max_lookups=MAX_LOOKUPS if s.planner_lookups else 0)
        result = backend.plan(prompt, PLAN_SCHEMA, cwd=self.workspace.root)
        cost, chars = result.cost_usd, len(prompt)
        plan = parse_plan(result.data, note_ids)

        looked_up = None
        allowed_lower = {a.lower() for a in allowed}
        wanted = [(r, n) for r, n in plan.lookups if r.lower() in allowed_lower][:MAX_LOOKUPS]
        if s.planner_lookups and wanted:
            looked_up = self._lookup(wanted)
            prompt = build_plan_prompt(**common, looked_up=looked_up)
            result = backend.plan(prompt, PLAN_SCHEMA, cwd=self.workspace.root)
            cost += result.cost_usd
            chars += len(prompt)
            plan = parse_plan(result.data, note_ids)
            self.db.update_cycle(cid, lookups=len(looked_up))
        self.db.update_cycle(cid, prompt_chars=chars)
        return PlanRun(
            plan=plan,
            data=result.data,
            cost=cost,
            related=related,
            looked_up=looked_up,
            guide=guide,
            repo_context=repo_ctx,
        )

    def _lookup(self, refs: list[tuple[str, int]]) -> list[dict]:
        found = []
        for repo, number in refs:
            try:
                found.append(self.github.item_context(repo, number))
            except GhError as e:
                found.append({"ref": f"{repo}#{number}", "error": f"could not fetch: {e}"[:300]})
        return found

    def _propose(
        self,
        cid: int,
        s: RuntimeSettings,
        backend: AgentBackend,
        notes: list[dict],
        snap: BoardSnapshot,
        allowed: set[str],
        run: PlanRun,
        revision: int,
        base_cost: float,
    ) -> None:
        """Record the plan as proposed actions, review it, and park it for approval."""
        plan = run.plan
        self.db.update_cycle(
            cid,
            summary=plan.summary,
            plan_json=json.dumps(run.data, indent=1),
            outcomes_json=[asdict(o) for o in plan.outcomes],
            revision=revision,
            review_json="",
        )
        # PRs last, so an issue filed in the same plan exists before its PR.
        order = sorted(range(len(plan.actions)), key=lambda i: plan.actions[i].type == "open_pr")
        ids: dict[int, int] = {}
        for i in order:
            a = plan.actions[i]
            ids[i] = self.db.add_action(
                cid,
                a.type,
                repo=a.repo,
                issue_number=a.issue_number,
                title=a.title,
                body=a.body or a.pr_instructions,
                rationale=a.rationale,
                note_ids=a.note_ids,
                payload=json.dumps(asdict(a)),
                status="skipped" if a.rejected else "proposed",
                detail=a.rejected,
                revision=revision,
            )

        cost = base_cost + run.cost
        if s.reviewer_enabled and (notes or any(not a.rejected for a in plan.actions)):
            self.db.update_cycle(cid, status="reviewing", cost_usd=cost)
            cost += self._review(cid, backend, notes, snap, allowed, run, ids)
        self.db.update_cycle(cid, status="awaiting_approval", cost_usd=cost)
        self.db.set_notes_status([n["id"] for n in notes], "pending")

    def _review(
        self,
        cid: int,
        backend: AgentBackend,
        notes: list[dict],
        snap: BoardSnapshot,
        allowed: set[str],
        run: PlanRun,
        ids: dict[int, int],
    ) -> float:
        plan = run.plan
        actions = []
        for i, a in enumerate(plan.actions):
            d = {k: v for k, v in asdict(a).items() if v not in (None, "", []) and k != "rejected"}
            d = {"index": i, **d}
            if a.rejected:
                d["blocked_by_guardrail"] = a.rejected
            actions.append(d)
        prompt = build_review_prompt(
            notes=notes,
            snapshot=snap,
            related=run.related,
            repos=sorted(allowed),
            plan_summary=plan.summary,
            actions=actions,
            outcomes=[asdict(o) for o in plan.outcomes],
            looked_up=run.looked_up,
            guide=run.guide,
            repo_context=run.repo_context,
        )
        try:
            result = backend.plan(prompt, REVIEW_SCHEMA, cwd=self.workspace.root)
        except AgentError as e:
            # A failed review shouldn't sink the plan: the user still decides.
            log.warning("Review for cycle %s failed: %s", cid, e)
            self.db.update_cycle(cid, review_json=json.dumps({"error": str(e)[:1000]}))
            return 0.0
        review = parse_review(result.data, len(plan.actions))
        for i, r in review.actions.items():
            self.db.update_action(
                ids[i],
                review_verdict=r.verdict,
                review_note=r.note,
                suggested_title=r.suggested_title,
                suggested_body=r.suggested_body,
            )
        stored = review.to_dict()
        for f in stored["findings"]:  # so the UI can point a finding at its action card
            if f["action_index"] is not None:
                f["action_id"] = ids.get(f["action_index"])
        self.db.update_cycle(cid, review_json=json.dumps(stored))
        return result.cost_usd

    def _after_proposal(
        self, cid: int, s: RuntimeSettings, backend: AgentBackend, snap: BoardSnapshot
    ) -> None:
        """Wait for the user, unless the approval mode says otherwise."""
        cycle = self.db.get_cycle(cid)
        assert cycle
        raw_review = json.loads(cycle["review_json"] or "{}")
        review = None if "error" in raw_review else review_from_json(raw_review)
        proposed = [a for a in self.db.actions_for_cycle(cid) if a["status"] == "proposed"]
        mode = s.approval_mode if s.approval_mode in APPROVAL_MODES else "always"

        if not proposed:
            # Nothing to approve (all no-action / clarify / blocked). Wrap up
            # unless the reviewer has something the user should see first.
            if review is None or review.clean:
                self._execute_cycle(cid, s, backend, snap, {}, by="auto")
            return
        if mode == "never" or (mode == "auto_when_clean" and review is not None and review.clean):
            decisions = {
                a["id"]: Decision(approve=not (mode == "never" and a["review_verdict"] == "drop"))
                for a in proposed
            }
            self._execute_cycle(cid, s, backend, snap, decisions, by="auto")

    # ---- decisions --------------------------------------------------------
    def _load(self, cid: int) -> tuple[dict, RuntimeSettings, AgentBackend, BoardSnapshot] | None:
        """Fresh settings, backend, and board for acting on a pending plan."""
        cycle = self.db.get_cycle(cid)
        if not cycle or cycle["status"] != "awaiting_approval":
            return None
        s = self.db.runtime_settings(self.env)
        try:
            backend = self.backend_factory(s)
            snap = self.board.sync(s)
        except (AgentError, GhError, OSError) as e:
            self.db.update_cycle(cid, error=f"Couldn't continue: {e}"[:4000])
            return None
        return cycle, s, backend, snap

    def _approve(self, cid: int, decisions: dict[int, Decision]) -> bool:
        loaded = self._load(cid)
        if not loaded:
            return False
        _, s, backend, snap = loaded
        self._execute_cycle(cid, s, backend, snap, decisions, by="user")
        return True

    def _revise(self, cid: int, feedback: str) -> bool:
        loaded = self._load(cid)
        if not loaded:
            return False
        cycle, s, backend, snap = loaded
        notes = self.db.cycle_notes(cid, "pending")
        previous = {
            "feedback": feedback,
            "previous_plan": json.loads(cycle["plan_json"] or "{}"),
            "review": json.loads(cycle["review_json"] or "{}") or None,
        }
        self.db.update_cycle(cid, status="planning", feedback=feedback, error="")
        try:
            allowed = set(s.repo_list) | snap.repos
            run = self._plan(cid, s, backend, notes, snap, allowed, revision=previous)
            self.board.mark_planned(snap.scope, snap.seq)
            self._guard(s, run.plan, allowed, snap)
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE actions SET status='superseded' WHERE cycle_id=? AND status IN ('proposed','skipped')",
                    (cid,),
                )
            self._propose(
                cid,
                s,
                backend,
                notes,
                snap,
                allowed,
                run,
                revision=cycle["revision"] + 1,
                base_cost=cycle["cost_usd"],
            )
        except EXPECTED as e:
            log.exception("Revision of cycle %s failed", cid)
            self.db.update_cycle(cid, status="awaiting_approval", error=f"Revision failed: {e}"[:4000])
            return False
        self._after_proposal(cid, s, backend, snap)
        return True

    def _discard(self, cid: int) -> bool:
        cycle = self.db.get_cycle(cid)
        if not cycle or cycle["status"] != "awaiting_approval":
            return False
        for a in self.db.actions_for_cycle(cid):
            if a["status"] == "proposed":
                self.db.update_action(a["id"], status="rejected", detail="Plan discarded.")
        for n in self.db.cycle_notes(cid, "pending"):
            self.db.set_note_status(n["id"], "skipped", "You discarded the plan for this note.")
        self.db.finish_cycle(cid, "rejected", decided_at=now())
        return True

    # ---- execution --------------------------------------------------------
    def _execute_cycle(
        self,
        cid: int,
        s: RuntimeSettings,
        backend: AgentBackend,
        snap: BoardSnapshot,
        decisions: dict[int, Decision],
        by: str,
    ) -> None:
        approved: list[tuple[int, Action]] = []
        for a in self.db.actions_for_cycle(cid):
            if a["status"] != "proposed":
                continue
            d = decisions.get(a["id"]) or Decision(approve=False)
            if not d.approve:
                why = "Dropped by the reviewer." if by == "auto" else "You declined this action."
                self.db.update_action(a["id"], status="rejected", detail=why)
                continue
            payload, edited = dict(a["payload"]), False
            for f in ("title", "body", "pr_instructions"):
                v = getattr(d, f)
                if v is not None and v.strip() != (payload.get(f) or "").strip():
                    payload[f], edited = v.strip(), True
            act = Action(**payload)
            self.db.update_action(
                a["id"],
                status="approved",
                title=act.title,
                body=act.body or act.pr_instructions,
                payload=json.dumps(asdict(act)),
                edited=int(edited),
            )
            approved.append((a["id"], act))

        self.db.update_cycle(cid, status="executing", decided_at=now())
        try:
            cost = self._execute_actions(cid, s, approved, snap.project, snap.items, backend)
            self._resolve_notes(cid, s.dry_run)
        except EXPECTED as e:  # per-action failures are caught inside; this is the rest
            log.exception("Executing cycle %s failed", cid)
            for n in self.db.cycle_notes(cid, "pending"):
                self.db.set_note_status(n["id"], "error", f"Cycle {cid} failed while running: {e}"[:500])
            self.db.finish_cycle(cid, "error", error=str(e)[:4000])
            return
        cycle = self.db.get_cycle(cid)
        self.db.finish_cycle(cid, "ok", cost_usd=(cycle or {}).get("cost_usd", 0) + cost)

    def _execute_actions(
        self,
        cid: int,
        s: RuntimeSettings,
        approved: list[tuple[int, Action]],
        project: ProjectInfo | None,
        board: list[BoardItem],
        backend: AgentBackend,
    ) -> float:
        created: dict[int, tuple[str, int]] = {}  # action id -> (repo, issue number)
        by_id = dict(approved)
        labelled: set[str] = set()
        cost = 0.0
        for aid, a in sorted(approved, key=lambda p: p[1].type == "open_pr"):
            if a.type == "open_pr" and not a.issue_number:
                a.issue_number = _linked_issue(a, by_id, created)
                if a.issue_number:
                    self.db.update_action(aid, issue_number=a.issue_number)
            if problem := shape_problem(a):  # e.g. the user blanked a required field
                self.db.update_action(aid, status="failed", detail=f"Not run: {problem}")
                continue
            if s.dry_run:
                self.db.update_action(aid, status="dry_run", detail="Dry run: nothing sent to GitHub.")
                continue
            try:
                url, detail, extra = self._do(cid, a, s, project, board, backend, labelled)
                cost += extra
                if a.type == "create_issue" and (n := number_from_url(url)):
                    created[aid] = (a.repo, n)
                self.db.update_action(aid, status="done", url=url, detail=detail)
            except (AgentError, GhError, GitError, OSError) as e:
                log.warning("Action %s (%s) failed: %s", aid, a.type, e)
                self.db.update_action(aid, status="failed", detail=str(e)[:4000])
        return cost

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
            if project is None:
                raise GhError("No GitHub Project configured")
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
            guide = self.guide_text()
            prompt = build_code_prompt(a.repo, wt.branch, wt.base, a.title, a.pr_instructions, issue, guide)
            result = backend.code(prompt, wt.path)
            cost = result.cost_usd
            files = self.workspace.changed_files(wt)
            if not result.ready:
                raise AgentError(f"Coding agent declined to propose the change: {result.summary[:1500]}")
            if not files:
                raise AgentError("Coding agent made no changes.")
            if bad := protected_changes(files):
                raise AgentError(f"Refusing to push changes to protected paths: {', '.join(bad)}")

            review_md, review_note = "", ""
            if s.review_prs:
                review_md, review_note, rcost = self._review_diff(a, wt, result, backend)
                cost += rcost

            refs = f"\n\nRefs #{a.issue_number}" if a.issue_number else ""
            self.workspace.commit_and_push(wt, f"{a.title}{refs}")
            pushed = True
            body = (a.body + "\n\n" if a.body else "") + result.summary
            if result.testing:
                body += f"\n\n### Testing\n{result.testing}"
            if review_md:
                body += f"\n\n{review_md}"
            body += refs + footer(a.note_ids, cid)
            url = gh.pr_create(a.repo, wt.branch, wt.base, a.title, body, cwd=wt.path, draft=True)
            detail = f"Draft PR from {wt.branch}; {len(files)} file(s) changed.{review_note}"
            board_note = self._add_to_board(s, project, url, "")
            if board_note:
                detail += f" {board_note}"
            return url, detail, cost
        finally:
            self.workspace.remove_worktree(wt, delete_branch=True)
            if not pushed:
                log.info("PR task for %s abandoned; branch %s discarded", a.repo, wt.branch)

    def _review_diff(self, a: Action, wt, result, backend: AgentBackend) -> tuple[str, str, float]:
        """Reviewer reads the diff before anything is pushed. A ``block``
        verdict stops the push; otherwise the review goes in the PR body."""
        prompt = build_diff_review_prompt(
            a.repo,
            a.title,
            a.pr_instructions,
            result.summary,
            result.testing,
            self.workspace.diff(wt),
            guide=self.guide_text(),
        )
        try:
            # cwd is the workspace root, not the worktree: the target repo's
            # own agent settings and hooks must not apply to the reviewer.
            r = backend.plan(prompt, DIFF_REVIEW_SCHEMA, cwd=self.workspace.root)
        except AgentError as e:
            md = f"### Gleaner review\n⚠️ The automated review of this diff failed ({e}); review it with extra care."
            return md, " Diff review failed.", 0.0
        dr = parse_diff_review(r.data)
        if dr.verdict == "block":
            points = "; ".join(f"{c['file']}: {c['comment']}" for c in dr.comments)
            raise AgentError(
                f"Reviewer blocked the change: {dr.summary}" + (f" ({points})" if points else "")
            )
        return dr.markdown(), f" Diff review: {dr.verdict}.", r.cost_usd

    # ---- notes ------------------------------------------------------------
    def _resolve_notes(self, cid: int, dry_run: bool) -> None:
        cycle = self.db.get_cycle(cid)
        assert cycle
        prefix = "Dry run - " if dry_run else ""
        outcomes = {o["note_id"]: o for o in json.loads(cycle["outcomes_json"] or "[]")}
        actions = [a for a in self.db.actions_for_cycle(cid) if a["status"] != "superseded"]
        unhandled: list[int] = []
        for n in self.db.cycle_notes(cid, "pending"):
            nid = n["id"]
            o = outcomes.get(nid)
            cited = [a for a in actions if nid in a["note_ids"]]
            ok = [a for a in cited if a["status"] in ("done", "dry_run")]
            if o is None:
                unhandled.append(nid)
            elif o["outcome"] == "needs_clarification":
                self.db.set_note_status(nid, "clarify", o["message"])
            elif o["outcome"] == "no_action":
                self.db.set_note_status(nid, "skipped", prefix + o["message"])
            elif ok:
                self.db.set_note_status(nid, "done", prefix + o["message"])
            elif cited and all(a["status"] == "rejected" for a in cited):
                self.db.set_note_status(nid, "skipped", "Not actioned: " + cited[0]["detail"])
            elif cited:
                reasons = "; ".join(f"{a['kind']}: {a['detail'] or a['status']}" for a in cited)
                self.db.set_note_status(nid, "error", f"Planned actions did not run - {reasons}"[:1000])
            else:
                unhandled.append(nid)
        if unhandled:
            self.db.release_unhandled(unhandled)


def _linked_issue(pr: Action, by_id: dict[int, Action], created: dict[int, tuple[str, int]]) -> int | None:
    for aid, (repo, number) in created.items():
        other = by_id[aid]
        if repo.lower() == pr.repo.lower() and set(other.note_ids) & set(pr.note_ids):
            return number
    return None
