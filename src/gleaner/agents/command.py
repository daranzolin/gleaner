"""Generic command backend: bring your own agent CLI.

Configure two shell-style command lines (parsed with ``shlex``; no shell is
invoked). The prompt is written to the command's stdin and also to a temp file.
Placeholders substituted into each argument:

* ``{prompt_file}`` - path to a file holding the prompt
* ``{schema_file}`` - path to the JSON Schema the plan must match (plan only)
* ``{workdir}``     - the directory the agent runs in

Plan command: stdout must contain a JSON object matching the schema (bare or in
a ```json fence). Code command: runs with cwd = the git worktree; stdout is
used as the change summary; exit code 0 means "ready to propose".
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from .base import AgentBackend, AgentError, CodeResult, PlanResult, extract_json_object


class CommandBackend(AgentBackend):
    name = "command"

    def __init__(self, plan_command: str, code_command: str = "", timeout: int = 2400):
        self.plan_command = plan_command.strip()
        self.code_command = code_command.strip()
        self.timeout = timeout

    def _argv(self, template: str, **subs: str) -> list[str]:
        if not template:
            raise AgentError("No command configured for this agent backend")
        argv = shlex.split(template)
        return [a.format_map(_SafeDict(subs)) for a in argv]

    def _run(self, argv: list[str], prompt: str, cwd: Path) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                argv, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=self.timeout
            )
        except FileNotFoundError as e:
            raise AgentError(f"Agent command not found: {argv[0]}") from e
        except subprocess.TimeoutExpired as e:
            raise AgentError(f"Agent command timed out after {self.timeout}s") from e

    def plan(self, prompt: str, schema: dict, cwd: Path) -> PlanResult:
        with tempfile.TemporaryDirectory(prefix="gleaner-") as tmp:
            pf = Path(tmp) / "prompt.md"
            sf = Path(tmp) / "schema.json"
            pf.write_text(prompt)
            sf.write_text(json.dumps(schema, indent=2))
            argv = self._argv(self.plan_command, prompt_file=str(pf), schema_file=str(sf), workdir=str(cwd))
            proc = self._run(argv, prompt, cwd)
        if proc.returncode != 0:
            raise AgentError(f"Plan command exited {proc.returncode}: {proc.stderr[-2000:]}")
        return PlanResult(data=extract_json_object(proc.stdout), raw=proc.stdout)

    def code(self, prompt: str, cwd: Path) -> CodeResult:
        with tempfile.TemporaryDirectory(prefix="gleaner-") as tmp:
            pf = Path(tmp) / "prompt.md"
            pf.write_text(prompt)
            argv = self._argv(self.code_command, prompt_file=str(pf), workdir=str(cwd), schema_file="")
            proc = self._run(argv, prompt, cwd)
        summary = proc.stdout.strip()[-4000:]
        return CodeResult(summary=summary, ready=proc.returncode == 0, raw=proc.stdout)

    def check(self) -> tuple[bool, str]:
        problems = []
        for label, cmd in (("plan", self.plan_command), ("code", self.code_command)):
            if not cmd:
                problems.append(f"{label} command not set")
                continue
            exe = shlex.split(cmd)[0]
            if not shutil.which(exe):
                problems.append(f"{label} command `{exe}` not on PATH")
        return (not problems, "; ".join(problems) or "ok")


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"
