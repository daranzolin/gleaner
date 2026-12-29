"""Agent backends. Add a new one by subclassing ``AgentBackend`` and
registering a factory in ``BACKENDS``."""

from __future__ import annotations

from collections.abc import Callable

from ..config import RuntimeSettings
from .base import AgentBackend, AgentError, CodeResult, PlanResult
from .claude_code import ClaudeCodeBackend
from .command import CommandBackend

BACKENDS: dict[str, tuple[str, Callable[[RuntimeSettings], AgentBackend]]] = {
    "claude-code": (
        "Claude Code (claude -p)",
        lambda s: ClaudeCodeBackend(
            model=s.claude_model,
            plan_budget_usd=s.claude_plan_budget_usd,
            code_budget_usd=s.claude_code_budget_usd,
            allowed_bash=s.claude_allowed_bash,
        ),
    ),
    "command": (
        "Custom command (any agent CLI)",
        lambda s: CommandBackend(plan_command=s.command_plan, code_command=s.command_code),
    ),
}


def make_backend(settings: RuntimeSettings) -> AgentBackend:
    try:
        _, factory = BACKENDS[settings.agent_backend]
    except KeyError as e:
        raise AgentError(f"Unknown agent backend {settings.agent_backend!r}") from e
    return factory(settings)


__all__ = [
    "BACKENDS",
    "AgentBackend",
    "AgentError",
    "CodeResult",
    "PlanResult",
    "make_backend",
]
