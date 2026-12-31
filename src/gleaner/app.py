"""FastAPI app: the split-screen notes / Gleaner UI, plan approval, activity
log, settings, JSON API, and the background scheduler."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from .agents import BACKENDS, make_backend
from .board import BoardCache, scope_for
from .config import Env, RuntimeSettings, get_env
from .cycle import CycleRunner, Decision
from .db import NOTE_KINDS, Database
from .github import GitHub
from .guide import GUIDE_MAX_CHARS, GUIDE_TEMPLATE, RepoContextCache, load_guide, save_guide
from .review import review_from_json

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}


class NoteIn(BaseModel):
    body: str
    kind: str = "todo"
    source: str = ""
    repo_hint: str = ""


class LocalOnlyMiddleware(BaseHTTPMiddleware):
    """Gleaner turns notes into GitHub actions, so a note is effectively a
    command. Refuse requests whose Host isn't local (DNS rebinding) and
    state-changing requests from another origin (CSRF from any web page)."""

    async def dispatch(self, request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
        if host not in LOCAL_HOSTS:
            return JSONResponse({"detail": "Host not allowed"}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin:
                o_host = (urlsplit(origin).hostname or "").lower()
                if o_host not in LOCAL_HOSTS:
                    return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
            elif request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
                return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
        return await call_next(request)


_REF = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")


def gh_link(ref: str) -> str | None:
    """'owner/name#12' -> its GitHub URL (GitHub redirects /issues/N to a PR)."""
    m = _REF.match((ref or "").strip())
    return f"https://github.com/{m.group(1)}/issues/{m.group(2)}" if m else None


def _spawn(fn: Callable, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def create_app(
    env: Env | None = None,
    runner: CycleRunner | None = None,
    start_scheduler: bool = True,
    background: Callable | None = None,
) -> FastAPI:
    """``background(fn, *args)`` runs long work (cycles, approvals); defaults
    to a daemon thread. Tests pass a synchronous runner."""
    env = env or get_env()
    db = Database(env.resolved_db_path)
    runner = runner or CycleRunner(db, env)
    run_bg = background or _spawn
    # "deciding": set by approve/revise before the background job starts, so
    # the page shown right after the redirect already reflects the decision.
    # The job's first step (a board sync) can take seconds before it updates
    # the cycle's status in the database.
    state = {"next_run": None, "last_tick": None, "deciding": None}

    async def scheduler() -> None:
        await asyncio.sleep(5)
        last_run: datetime | None = None
        while True:
            s = db.runtime_settings(env)
            interval = timedelta(minutes=max(1, s.interval_minutes))
            now = datetime.now(UTC)
            if not s.scheduler_enabled:
                state["next_run"] = None
            elif last_run is None or now >= last_run + interval:
                last_run = now
                state["next_run"] = now + interval
                try:
                    await asyncio.to_thread(runner.run, "schedule")
                except Exception:  # never let the loop die
                    log.exception("Scheduled cycle crashed")
            else:
                state["next_run"] = last_run + interval
            await asyncio.sleep(30)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        reset = db.reset_stuck()
        if reset:
            log.info("Returned %d interrupted note(s) to the queue", reset)
        task = asyncio.create_task(scheduler()) if start_scheduler else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Gleaner", lifespan=lifespan)
    app.add_middleware(LocalOnlyMiddleware)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["ghlink"] = gh_link
    app.state.db = db
    app.state.runner = runner

    def stage() -> tuple[str, dict | None]:
        """What Gleaner is doing: planning / reviewing / executing /
        awaiting (a plan needs the user) / idle."""
        active = db.active_cycle()
        if active:
            return ("planning" if active["status"] == "running" else active["status"]), active
        deciding = state["deciding"]
        if deciding:
            cycle = db.get_cycle(deciding["cycle_id"])
            if cycle and cycle["status"] == "awaiting_approval":
                return deciding["stage"], cycle
        pending = db.pending_cycle()
        if pending:
            return "awaiting", pending
        return "idle", None

    def ctx(request: Request, **extra) -> dict:
        s = db.runtime_settings(env)
        st, _ = stage()
        return {
            "request": request,
            "settings": s,
            "counts": db.note_counts(),
            "running": runner.running,
            "stage": st,
            "next_run": state["next_run"],
            "kinds": NOTE_KINDS,
            **extra,
        }

    def panel() -> dict:
        """Data for Gleaner's side of the split screen."""
        st, cycle = stage()
        if cycle is None:  # idle: show the latest cycle that did something
            cycle = next((c for c in db.list_cycles(15) if c["status"] != "skipped"), None)
        if cycle is None:
            return {"stage": st, "cycle": None}
        actions = [a for a in db.actions_for_cycle(cycle["id"]) if a["status"] != "superseded"]
        raw = json.loads(cycle.get("review_json") or "{}")
        review = None if not raw or "error" in raw else review_from_json(raw)
        aid_by_index = {}  # reviewer findings point at plan indices
        for f in raw.get("findings", []) if review else []:
            if f.get("action_id"):
                aid_by_index[f.get("action_index")] = f["action_id"]
        note_ids = json.loads(cycle.get("note_ids") or "[]")
        notes = {n["id"]: n for n in (db.get_note(i) for i in note_ids) if n}
        raw_outcomes = json.loads(cycle.get("outcomes_json") or "[]")
        outcomes = [
            {**o, "note": notes.get(o["note_id"])} for o in raw_outcomes if o.get("outcome") != "actioned"
        ]
        if cycle.get("plan_json"):  # only meaningful once there is a plan
            covered = {o["note_id"] for o in raw_outcomes}
            outcomes += [
                {
                    "note_id": nid,
                    "outcome": "unaddressed",
                    "message": "The planner didn't address this note; it goes back to the queue.",
                    "note": n,
                }
                for nid, n in notes.items()
                if nid not in covered
            ]
        return {
            "stage": st,
            "cycle": cycle,
            "actions": actions,
            "proposed": [a for a in actions if a["status"] == "proposed"],
            "review": review,
            "review_error": raw.get("error", ""),
            "aid_by_index": aid_by_index,
            "outcomes": outcomes,
            "notes": notes,
        }

    def redirect(url: str = "/") -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def decide_bg(cycle_id: int, shown_stage: str, fn: Callable, *args) -> None:
        """Run a decision in the background, showing ``shown_stage`` until the
        job updates the cycle itself (or gives up and leaves it pending)."""
        state["deciding"] = {"cycle_id": cycle_id, "stage": shown_stage}

        def job() -> None:
            try:
                fn(*args)
            finally:
                if state["deciding"] and state["deciding"]["cycle_id"] == cycle_id:
                    state["deciding"] = None

        run_bg(job)

    def kick(trigger: str) -> bool:
        if runner.running:
            return False
        run_bg(runner.run, trigger)
        return True

    # ---- pages ----------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, status: str = ""):
        notes = db.list_notes(status or None)
        actions = db.actions_for_notes([n["id"] for n in notes])
        return templates.TemplateResponse(
            request,
            "index.html",
            ctx(request, notes=notes, actions=actions, filter=status, panel=panel()),
        )

    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request):
        cycles = db.list_cycles(50)
        for c in cycles:
            c["actions"] = db.actions_for_cycle(c["id"])
            raw = json.loads(c.get("review_json") or "{}")
            c["review"] = None if not raw or "error" in raw else review_from_json(raw)
            c["review_error"] = raw.get("error", "")
        return templates.TemplateResponse(request, "activity.html", ctx(request, cycles=cycles))

    # ---- guide & repo context -------------------------------------------
    def context_repos(s: RuntimeSettings) -> list[str]:
        """Repos the agents may act on: the configured list plus the board's."""
        repos = {r.lower(): r for r in BoardCache(db, runner.github).repos(scope_for(s))}
        repos.update({r.lower(): r for r in s.repo_list})
        return sorted(repos.values(), key=str.lower)

    @app.get("/guide", response_class=HTMLResponse)
    def guide_page(request: Request, saved: int = 0, template: int = 0):
        s = db.runtime_settings(env)
        guide = load_guide(env.resolved_guide_path)
        contexts = {c["repo"].lower(): c for c in RepoContextCache(db, runner.github).list_cached()}
        return templates.TemplateResponse(
            request,
            "guide.html",
            ctx(
                request,
                guide=guide,
                saved=saved,
                use_template=bool(template) and guide.is_blank,
                template=GUIDE_TEMPLATE,
                max_chars=GUIDE_MAX_CHARS,
                repos=context_repos(s),
                contexts=contexts,
            ),
        )

    @app.post("/guide")
    def save_guide_route(text: str = Form("")):
        save_guide(env.resolved_guide_path, text)
        return redirect("/guide?saved=1")

    @app.post("/guide/refresh-context")
    def refresh_context():
        s = db.runtime_settings(env)
        if s.repo_context_enabled:
            run_bg(RepoContextCache(db, runner.github).get, context_repos(s), True)
        return redirect("/guide")

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, saved: int = 0):
        s = db.runtime_settings(env)
        gh = GitHub()
        logged_in, scopes, _ = gh.auth_scopes()
        try:
            agent_ok, agent_msg = make_backend(s).check()
        except Exception as e:  # noqa: BLE001 - surface any backend setup error on the page
            agent_ok, agent_msg = False, str(e)
        health = {
            "gh_logged_in": logged_in,
            "gh_scopes": scopes,
            "gh_project_write": "project" in scopes,
            "agent_ok": agent_ok,
            "agent_msg": agent_msg,
            "db_path": str(env.resolved_db_path),
            "workspace": str(env.resolved_workspace_dir),
            "board": BoardCache(db, gh).stats(scope_for(s)),
        }
        return templates.TemplateResponse(
            request,
            "settings.html",
            ctx(request, health=health, backends=BACKENDS, saved=saved),
        )

    # ---- form actions ---------------------------------------------------
    @app.post("/notes")
    def add_note(
        body: str = Form(...),
        kind: str = Form("todo"),
        source: str = Form(""),
        repo_hint: str = Form(""),
    ):
        try:
            db.add_note(body, kind, source, repo_hint)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return redirect()

    @app.post("/notes/{note_id}/edit")
    def edit_note(
        note_id: int,
        body: str = Form(...),
        kind: str = Form("todo"),
        source: str = Form(""),
        repo_hint: str = Form(""),
    ):
        note = db.get_note(note_id)
        if not note:
            raise HTTPException(404)
        if note["status"] == "processing":
            raise HTTPException(409, "The agent is working on this note right now")
        if note["status"] == "pending":
            raise HTTPException(
                409, "This note is in a plan waiting for your decision: revise or discard it first"
            )
        db.update_note(note_id, body, kind, source, repo_hint)
        return redirect()

    @app.post("/notes/{note_id}/clarify")
    def clarify(note_id: int, answer: str = Form(...)):
        try:
            db.append_clarification(note_id, answer)
        except KeyError as e:
            raise HTTPException(404) from e
        return redirect()

    @app.post("/notes/{note_id}/requeue")
    def requeue(note_id: int):
        note = db.get_note(note_id)
        if note and note["status"] in ("pending", "processing"):
            raise HTTPException(409, "This note is already in a plan")
        db.requeue_note(note_id)
        return redirect()

    @app.post("/notes/{note_id}/skip")
    def skip(note_id: int):
        db.set_note_status(note_id, "skipped", "Skipped by you.")
        return redirect()

    @app.post("/notes/{note_id}/delete")
    def delete(note_id: int):
        db.delete_note(note_id)
        return redirect()

    @app.post("/notes/requeue-dry-run")
    def requeue_dry_run():
        db.requeue_dry_run()
        return redirect()

    @app.post("/run")
    def run_now():
        kick("manual")
        return redirect("/")

    # ---- decisions on a pending plan ------------------------------------
    def pending_or_404(cycle_id: int) -> dict:
        cycle = db.get_cycle(cycle_id)
        if not cycle or cycle["status"] != "awaiting_approval":
            raise HTTPException(409, "That plan isn't waiting for a decision any more")
        if runner.running or state["deciding"]:
            raise HTTPException(409, "Gleaner is busy; try again in a moment")
        return cycle

    @app.post("/cycles/{cycle_id}/approve")
    async def approve(cycle_id: int, request: Request):
        pending_or_404(cycle_id)
        form = await request.form()
        chosen = {str(v) for v in form.getlist("approve")}
        decisions: dict[int, Decision] = {}
        for a in db.actions_for_cycle(cycle_id):
            if a["status"] != "proposed":
                continue
            aid = a["id"]

            def field(name: str, aid: int = aid) -> str | None:
                v = form.get(f"{name}_{aid}")
                return None if v is None else str(v)

            decisions[aid] = Decision(
                approve=str(aid) in chosen,
                title=field("title"),
                body=field("body"),
                pr_instructions=field("instr"),
            )
        decide_bg(cycle_id, "executing", runner.approve, cycle_id, decisions)
        return redirect()

    @app.post("/cycles/{cycle_id}/revise")
    def revise(cycle_id: int, feedback: str = Form(...)):
        pending_or_404(cycle_id)
        if not feedback.strip():
            raise HTTPException(400, "Say what should change")
        decide_bg(cycle_id, "planning", runner.revise, cycle_id, feedback.strip())
        return redirect()

    @app.post("/cycles/{cycle_id}/discard")
    def discard(cycle_id: int):
        pending_or_404(cycle_id)
        runner.discard(cycle_id)
        return redirect()

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        values: dict[str, str] = {}
        bools = {k for k, v in RuntimeSettings.__dataclass_fields__.items() if v.type == "bool"}
        for key in RuntimeSettings.keys():  # noqa: SIM118 - classmethod, not dict.keys
            if key in bools:
                values[key] = "true" if form.get(key) else "false"
            elif key in form:
                values[key] = str(form.get(key)).strip()
        if values.get("agent_backend") and values["agent_backend"] not in BACKENDS:
            raise HTTPException(400, "Unknown agent backend")
        db.save_settings(values)
        return redirect("/settings?saved=1")

    # ---- JSON API (for scripts, shortcuts, launchers) ---------------------
    @app.get("/api/notes")
    def api_notes(status: str = ""):
        return db.list_notes(status or None)

    @app.post("/api/notes", status_code=201)
    def api_add(note: NoteIn):
        try:
            nid = db.add_note(note.body, note.kind, note.source, note.repo_hint)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return db.get_note(nid)

    @app.post("/api/run", status_code=202)
    def api_run():
        return {"started": kick("manual")}

    @app.get("/api/status")
    def api_status():
        st, cycle = stage()
        return {
            "running": runner.running,
            "stage": st,
            "cycle_id": cycle["id"] if cycle else None,
            "counts": db.note_counts(),
            "next_run": state["next_run"].isoformat() if state["next_run"] else None,
        }

    return app
