"""FastAPI app: capture UI, activity log, settings, JSON API, and the
background scheduler."""

from __future__ import annotations

import asyncio
import logging
import threading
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
from .cycle import CycleRunner
from .db import NOTE_KINDS, Database
from .github import GitHub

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


def create_app(
    env: Env | None = None,
    runner: CycleRunner | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    env = env or get_env()
    db = Database(env.resolved_db_path)
    runner = runner or CycleRunner(db, env)
    state = {"next_run": None, "last_tick": None}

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
    app.state.db = db
    app.state.runner = runner

    def ctx(request: Request, **extra) -> dict:
        s = db.runtime_settings(env)
        return {
            "request": request,
            "settings": s,
            "counts": db.note_counts(),
            "running": runner.running,
            "next_run": state["next_run"],
            "kinds": NOTE_KINDS,
            **extra,
        }

    def redirect(url: str = "/") -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def kick(trigger: str) -> bool:
        if runner.running:
            return False
        threading.Thread(target=runner.run, args=(trigger,), daemon=True).start()
        return True

    # ---- pages ----------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, status: str = ""):
        notes = db.list_notes(status or None)
        actions = db.actions_for_notes([n["id"] for n in notes])
        return templates.TemplateResponse(
            request, "index.html", ctx(request, notes=notes, actions=actions, filter=status)
        )

    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request):
        cycles = db.list_cycles(50)
        for c in cycles:
            c["actions"] = db.actions_for_cycle(c["id"])
        return templates.TemplateResponse(request, "activity.html", ctx(request, cycles=cycles))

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
        return redirect("/activity")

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
        return {
            "running": runner.running,
            "counts": db.note_counts(),
            "next_run": state["next_run"].isoformat() if state["next_run"] else None,
        }

    return app
