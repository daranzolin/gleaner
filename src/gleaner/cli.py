"""Command line: ``gleaner serve | add | list | run | guide``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
import sys

from .config import get_env
from .db import NOTE_KINDS, Database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gleaner", description="Notes in, GitHub work out.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the web app and background agent")
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)
    p_serve.add_argument("--no-scheduler", action="store_true", help="UI only; no background cycles")

    p_add = sub.add_parser("add", help="Capture a note")
    p_add.add_argument("text", nargs="*", help="Note text (or pipe it on stdin)")
    p_add.add_argument("-k", "--kind", choices=NOTE_KINDS, default="todo")
    p_add.add_argument("-s", "--source", default="", help="e.g. 'standup', 'from Maria'")
    p_add.add_argument("-r", "--repo", default="", help="owner/name hint")

    p_list = sub.add_parser("list", help="List notes")
    p_list.add_argument("--status")
    p_list.add_argument("--json", action="store_true")

    sub.add_parser("run", help="Run one agent cycle now, in the foreground")

    p_guide = sub.add_parser("guide", help="Show or edit your guide for the agents")
    p_guide.add_argument(
        "--edit", action="store_true", help="Open it in $EDITOR (created from an example if missing)"
    )

    args = parser.parse_args(argv)
    env = get_env()
    logging.basicConfig(level=env.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "serve":
        import uvicorn

        from .app import create_app

        host = args.host or env.host
        if host not in ("127.0.0.1", "localhost", "::1"):
            print(
                "Refusing to bind to a non-local address: Gleaner has no login and turns "
                "notes into GitHub actions.",
                file=sys.stderr,
            )
            return 2
        app = create_app(env, start_scheduler=not args.no_scheduler)
        uvicorn.run(app, host=host, port=args.port or env.port, log_level=env.log_level.lower())
        return 0

    db = Database(env.resolved_db_path)

    if args.cmd == "add":
        text = " ".join(args.text) if args.text else sys.stdin.read()
        try:
            nid = db.add_note(text, args.kind, args.source, args.repo)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"Saved note {nid}.")
        return 0

    if args.cmd == "list":
        notes = db.list_notes(args.status)
        if args.json:
            print(json.dumps(notes, indent=2))
        else:
            for n in notes:
                first = n["body"].splitlines()[0][:80]
                print(f"{n['id']:>5}  {n['status']:<10} {n['kind']:<11} {first}")
        return 0

    if args.cmd == "guide":
        from .guide import GUIDE_TEMPLATE, load_guide, save_guide

        path = env.resolved_guide_path
        if args.edit:
            if not path.exists():
                save_guide(path, GUIDE_TEMPLATE)
            editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
            return subprocess.call([*shlex.split(editor), str(path)])
        guide = load_guide(path)
        if not guide.exists or guide.is_blank:
            print(f"No guide yet. Create one with `gleaner guide --edit` or on the Guide page.\n  {path}")
            return 0
        note = " (over the limit; only the start is used)" if guide.truncated else ""
        print(f"{path} - {len(guide.text):,} characters{note}\n")
        print(guide.text)
        return 0

    if args.cmd == "run":
        from .cycle import CycleRunner

        cid = CycleRunner(db, env).run("cli")
        if cid is None:
            print("Nothing ran (another cycle is running).")
            return 0
        c = db.get_cycle(cid)
        assert c
        print(f"Cycle {cid}: {c['status']}{' (dry run)' if c['dry_run'] else ''}")
        if c["summary"]:
            print(c["summary"])
        for a in db.actions_for_cycle(cid):
            print(f"  - {a['kind']:<13} {a['status']:<8} {a['repo']} {a['title'] or ''} {a['url']}".rstrip())
            if a["detail"] and a["status"] in ("failed", "skipped"):
                print(f"      {a['detail']}")
            if a.get("review_verdict"):
                print(f"      reviewer: {a['review_verdict']} - {a['review_note']}")
        if c["status"] == "awaiting_approval":
            print(
                f"\nWaiting for your decision: open http://{env.host}:{env.port}/ to approve, revise, or discard."
            )
        if c["error"]:
            print(f"error: {c['error']}", file=sys.stderr)
            return 1
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
