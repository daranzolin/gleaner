"""Claude Code backend: drives the ``claude`` CLI headless (``claude -p``).

Reuses whatever login Claude Code already has. Planning runs with no tools and
``--json-schema`` structured output; coding runs inside the worktree with file
tools, an allowlist of Bash commands, and git push / gh explicitly denied.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

from .base import AgentBackend, AgentError, CodeResult, PlanResult, extract_json_object

log = logging.getLogger(__name__)

CODE_RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "testing": {"type": "string"},
        "ready": {"type": "boolean"},
    },
    "required": ["summary", "testing", "ready"],
    "additionalProperties": False,
}

ALWAYS_DENIED = [
    "Bash(git push:*)",
    "Bash(git commit:*)",
    "Bash(git remote:*)",
    "Bash(git config:*)",
    "Bash(gh:*)",
    "Bash(curl:*)",
    "Bash(wget:*)",
    "Bash(rm -rf:*)",
    "WebFetch",
    "WebSearch",
]


class ClaudeCodeBackend(AgentBackend):
    name = "claude-code"

    def __init__(
        self,
        model: str = "",
        plan_budget_usd: float = 1.0,
        code_budget_usd: float = 5.0,
        allowed_bash: str = "",
        claude_path: str | None = None,
        plan_timeout: int = 900,
        code_timeout: int = 2400,
    ):
        self.claude = claude_path or shutil.which("claude") or "claude"
        self.model = model.strip()
        self.plan_budget = plan_budget_usd
        self.code_budget = code_budget_usd
        self.allowed_bash = [p.strip() for p in allowed_bash.split(",") if p.strip()]
        self.plan_timeout = plan_timeout
        self.code_timeout = code_timeout

    def _base_args(self) -> list[str]:
        args = [
            self.claude,
            "-p",
            "--output-format",
            "json",
            "--no-session-persistence",
            # Skip the user's MCP servers: they add large tool definitions to
            # every call and Gleaner's agent does not need them.
            "--strict-mcp-config",
        ]
        if self.model:
            args += ["--model", self.model]
        return args

    def _run(self, args: list[str], prompt: str, cwd: Path, timeout: int) -> dict:
        log.info("claude: running in %s", cwd)
        try:
            proc = subprocess.run(
                args, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout
            )
        except FileNotFoundError as e:
            raise AgentError("`claude` CLI not found on PATH") from e
        except subprocess.TimeoutExpired as e:
            raise AgentError(f"Claude Code timed out after {timeout}s") from e
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            tail = (proc.stderr or proc.stdout)[-2000:]
            raise AgentError(f"Claude Code returned non-JSON output (exit {proc.returncode}): {tail}") from e
        if envelope.get("is_error"):
            raise AgentError(
                f"Claude Code error: {envelope.get('result') or envelope.get('api_error') or envelope.get('subtype')}"
            )
        return envelope

    def plan(self, prompt: str, schema: dict, cwd: Path) -> PlanResult:
        args = self._base_args() + [
            "--tools",
            "",
            "--json-schema",
            json.dumps(schema),
            "--max-budget-usd",
            f"{self.plan_budget:.2f}",
        ]
        env = self._run(args, prompt, cwd, self.plan_timeout)
        data = env.get("structured_output")
        if not isinstance(data, dict):
            data = extract_json_object(str(env.get("result", "")))
        return PlanResult(
            data=data, raw=str(env.get("result", "")), cost_usd=float(env.get("total_cost_usd") or 0)
        )

    def code(self, prompt: str, cwd: Path) -> CodeResult:
        args = self._base_args() + [
            "--tools",
            "Read,Edit,Write,Glob,Grep,Bash",
            "--permission-mode",
            "acceptEdits",
            # Don't load the target repo's .claude/settings*.json: a repo
            # must not be able to widen the agent's permissions or add hooks.
            "--setting-sources",
            "user",
            "--json-schema",
            json.dumps(CODE_RESULT_SCHEMA),
            "--max-budget-usd",
            f"{self.code_budget:.2f}",
            "--disallowedTools",
            ",".join(ALWAYS_DENIED),
        ]
        if self.allowed_bash:
            args += ["--allowedTools", ",".join(self.allowed_bash)]
        env = self._run(args, prompt, cwd, self.code_timeout)
        data = env.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = extract_json_object(str(env.get("result", "")))
            except AgentError:
                data = {"summary": str(env.get("result", "")), "testing": "", "ready": True}
        return CodeResult(
            summary=str(data.get("summary", "")),
            testing=str(data.get("testing", "")),
            ready=bool(data.get("ready", True)),
            raw=str(env.get("result", "")),
            cost_usd=float(env.get("total_cost_usd") or 0),
        )

    def check(self) -> tuple[bool, str]:
        path = shutil.which(self.claude) if not Path(self.claude).is_absolute() else self.claude
        if not path:
            return False, "`claude` CLI not found on PATH"
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)
        return out.returncode == 0, out.stdout.strip() or out.stderr.strip()
