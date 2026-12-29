# Gleaner

**Scattered notes in, organized GitHub work out.**

You jot things down as they come: TODOs from a meeting, half-formed thoughts,
direct instructions from your supervisor. Every so often, a background agent
reads the new notes alongside your GitHub Project board. It files issues,
comments on existing ones, moves items between statuses, and opens **draft**
pull requests for small, well-specified changes. Anything it can't act on comes
back to you as a question.

Gleaner is agent-agnostic. It ships with a [Claude Code](https://code.claude.com)
backend, and you can plug in any other agent CLI from the Settings page.

```
 notes (web UI / CLI / API)
        │
        ▼
 ┌─────────────┐  every N min   ┌──────────────────────────┐
 │  SQLite DB  │ ─────────────▶ │ 1. snapshot board (gh)   │
 └─────────────┘                │ 2. agent: plan (JSON)    │
        ▲                       │ 3. guardrails            │
        │  outcomes, links      │ 4. execute via gh / git  │
        └────────────────────── │    PRs: agent edits a    │
                                │    worktree; Gleaner     │
                                │    commits + opens draft │
                                └──────────────────────────┘
```

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/), the [GitHub CLI](https://cli.github.com)
(`gh`), and an agent CLI (the default is Claude Code's `claude`, signed in).

```sh
uv sync
gh auth refresh -s project     # lets Gleaner add issues to your board and set status
uv run gleaner serve           # http://127.0.0.1:8765
```

Then open **Settings**:

1. **GitHub**: set the Project owner (`@me`, a user, or an org) and number
   (from `github.com/users/<you>/projects/<N>`). Optionally list extra repos.
   Repos with items on the board are allowed automatically.
2. **Agent**: keep *Claude Code*, or choose *Custom command* (see below).
3. Leave **Dry run** on at first. Cycles plan and record everything on the
   Activity page but send nothing to GitHub. When the plans look right, turn it
   off and click **Requeue dry-run notes** on the Notes page.

### Capturing notes

- **Web**: type, pick *TODO / Thought / From supervisor*, and press ⌘↵.
- **CLI**: `uv run gleaner add -k instruction -s "1:1" "Ship the CSV export before Friday"`
  (or pipe text on stdin).
- **HTTP** (for Raycast, Shortcuts, Alfred, etc.):
  `curl -X POST localhost:8765/api/notes -H 'Content-Type: application/json' -d '{"body":"…","kind":"todo"}'`

Other commands: `gleaner list [--status clarify]` and `gleaner run` (one
cycle in the foreground, printing the plan and results).

### What happens to a note

| Status | Meaning |
|---|---|
| Queued | Waiting for the next cycle |
| Agent working | Claimed by a running cycle |
| Done | Actioned. Links to the issues, comments, and PRs appear under the note |
| Needs you | The agent asked a question. Answer inline and the note goes back to the queue |
| No action | A thought with no work implied, with the agent's one-line reason |
| Problem | Planned actions failed or were refused, or the note was retried 3 times |

Each note has **Edit**, **Send to agent again**, and **Delete** controls.

## How a cycle works

1. **Sync the board cache.** Gleaner fetches the whole board (one `gh` call,
   about 1 API request per 100 items) and records it in SQLite. GitHub Projects
   has no "changed since" query, so the fetch is always complete. The cache
   tracks what was added, changed (title, status, labels, body) or left the board
   since the planner last looked. Without a Project configured, it reads open
   issues from the listed repos. If the fetch fails, no notes are claimed.
2. **Claim** up to 50 queued notes. Scheduled cycles with nothing queued stop
   before any GitHub or model call. With *Review the board even when there are
   no new notes* on, they call the model only when the board has changed.
3. **Plan.** The prompt carries:
   - a **one-line index** of every open item (`owner/repo#12 [Status] Title {labels}`),
   - **full detail** for up to 20 items that changed since the planner last looked,
   - **full detail** for up to 15 items that look related to the new notes:
     explicit `#12` or URL references first, then shared words, with words common
     across the board weighted down.

   That's roughly 5–8× smaller than sending every item in full (about 41K → 5–8K
   tokens on a 200-item board). If the planner needs more, it lists items in
   `lookups`. Gleaner fetches them with their comment threads and asks once more.
   The second answer is final, and lookups can be turned off in Settings. The
   result is JSON matching `PLAN_SCHEMA` in `src/gleaner/plan.py`, using four
   action types (`create_issue`, `comment`, `set_status`, `open_pr`) plus one
   outcome per note. The Activity page shows each cycle's prompt size and
   lookup count.
4. **Guardrails** refuse an action whose repo is neither on the board nor in
   your list. They also enforce the per-cycle action and PR limits and the
   *Allow PRs* toggle.
5. **Execute.** Gleaner makes every GitHub write itself through `gh`, using
   your existing auth. Issues get a `gleaner` label and a footer naming the
   cycle and note, then go on the board. For `open_pr`, Gleaner:
   - cuts a fresh worktree on `gleaner/<slug>-<timestamp>` from the remote default branch
     (clones are cached under `~/.gleaner/workspace`),
   - runs the agent's *code* step inside the worktree,
   - refuses to propose if the agent declined, changed nothing, or touched CI
     config (`.github/workflows/`, …),
   - commits, pushes the branch, opens a **draft** PR that references the issue,
     adds it to the board, and removes the worktree.

Gleaner never merges, never pushes to a default branch, and never force-pushes.

## Choosing an agent

Agents do two jobs, defined in `src/gleaner/agents/base.py`:

- **plan**: read a prompt and return a JSON object matching a schema. No tools needed.
- **code**: edit files in a git worktree (the working directory), then report a
  summary. It must not commit, push, or call GitHub.

### Claude Code (default)

Runs `claude -p` headless with your existing Claude Code login.

- Planning runs with no tools and `--json-schema` structured output.
- Coding gets `Read, Edit, Write, Glob, Grep, Bash`, but Bash is limited to the
  allowlist on the Settings page (git status/diff/log and common test runners
  by default). `git push`, `git commit`, `gh`, `curl`, `wget`, and web tools
  are always denied.
- `--setting-sources user` keeps a target repo's `.claude/settings.json` from
  widening permissions or adding hooks. `--strict-mcp-config` keeps your MCP
  servers out of the context, which cut a triage call from about $0.08 to well
  under $0.01 in testing.
- Per-run dollar caps come from `--max-budget-usd`. The model is blank by
  default, which means your Claude Code default; set e.g. `sonnet` for cheaper
  triage.

### Custom command (any agent CLI)

Set a **triage command** and a **coding command** in Settings. Each is parsed
with `shlex` and run without a shell. The prompt arrives on stdin. These
placeholders are substituted into arguments:

| Placeholder | Value |
|---|---|
| `{prompt_file}` | File containing the prompt |
| `{schema_file}` | JSON Schema the plan must match (triage only) |
| `{workdir}` | Directory the agent runs in (the worktree, for coding) |

The triage command's stdout must contain the plan JSON, bare or in a
```` ```json ```` fence. The coding command runs with cwd set to the worktree.
Its stdout becomes the PR description, and exit code 0 means "ready to propose".

Illustrative shapes (check your tool's current flags):

```text
triage:  codex exec --output-schema {schema_file} -
coding:  codex exec --full-auto -
triage:  my-agent plan --schema {schema_file} --prompt-file {prompt_file}
```

To add a first-class backend, subclass `AgentBackend` and register it in
`BACKENDS` (`src/gleaner/agents/__init__.py`). It then appears in Settings.

## Configuration

Settings saved in the UI live in the database and take precedence. Defaults come
from `GLEANER_*` environment variables, or from a `.env` file in the working directory:

| Variable | Default | |
|---|---|---|
| `GLEANER_HOME` | `~/.gleaner` | Database and workspace root |
| `GLEANER_DB_PATH` / `GLEANER_WORKSPACE_DIR` | under home | Override either |
| `GLEANER_HOST` / `GLEANER_PORT` | `127.0.0.1` / `8765` | Non-local hosts are refused |
| `GLEANER_AGENT_BACKEND` | `claude-code` | or `command` |
| `GLEANER_PROJECT_OWNER` / `GLEANER_PROJECT_NUMBER` | | GitHub Project v2 |
| `GLEANER_REPOS` | | Comma-separated `owner/name` |
| `GLEANER_DRY_RUN` | `true` | |
| `GLEANER_INTERVAL_MINUTES` | `30` | |
| `GLEANER_MAX_ACTIONS_PER_CYCLE` / `GLEANER_MAX_PRS_PER_CYCLE` | `10` / `1` | |

## Security model

A note is effectively a command to an agent that can write to GitHub, so:

- The server binds to localhost only. `gleaner serve` refuses other hosts,
  because there is no login.
- Requests with a non-local `Host` header are rejected (DNS rebinding), and so
  are cross-origin POSTs (CSRF). A web page you visit can't inject notes.
- GitHub content (issue bodies, comments) is passed to the agent as data,
  fenced and labelled untrusted. The planner may only target allowed repos,
  and Gleaner, not the agent, makes every GitHub write.
- Notes are treated as private. The planner is told not to mention their source
  (a meeting, a supervisor) in anything it writes to GitHub.
- No tokens are stored. Gleaner uses `gh`'s and the agent CLI's own auth.

## Development

```sh
uv run pytest          # 43 tests: cycle, board cache diffing + relevance, lookups, guardrails, real-git worktrees, web/CSRF, CLI
uv run ruff check src tests && uv run ruff format src tests
```

Layout: `config.py` (env + runtime settings), `db.py` (SQLite),
`github.py` (`gh` wrapper), `workspace.py` (clones/worktrees),
`board.py` (board cache, change tracking, relevance), `plan.py` (schema + guardrails), `prompts.py`, `cycle.py` (orchestrator),
`agents/` (backends), `app.py` (FastAPI UI, API, scheduler), `cli.py`.

Gleaner runs as a single-user local process. Running it as a shared or cloud
service would need authentication, a hosted database, and service credentials
for GitHub and the agent. That's deliberately out of scope for now.
