"""The agent contract.

Gleaner is agent-agnostic. A backend only has to do two things:

* ``plan``  - read a prompt and return a JSON object matching a schema. No
  tools are needed; all context is in the prompt.
* ``code``  - work inside a git worktree (``cwd``) to make the change a prompt
  describes, then return a short summary. It must not commit, push, or call
  GitHub - Gleaner does that after inspecting the diff.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


class AgentError(RuntimeError):
    pass


@dataclass
class PlanResult:
    data: dict
    raw: str = ""
    cost_usd: float = 0.0


@dataclass
class CodeResult:
    summary: str
    ready: bool = True  # False = agent says the change should not be proposed
    testing: str = ""
    raw: str = ""
    cost_usd: float = 0.0


class AgentBackend(ABC):
    name: str = "base"

    @abstractmethod
    def plan(self, prompt: str, schema: dict, cwd: Path) -> PlanResult: ...

    @abstractmethod
    def code(self, prompt: str, cwd: Path) -> CodeResult: ...

    def check(self) -> tuple[bool, str]:
        """Cheap availability check for the Settings page (no model call)."""
        return True, "ok"


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def extract_json_object(text: str) -> dict:
    """Pull a JSON object out of free-form agent output (fenced or bare)."""
    text = text.strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    for m in _FENCE.finditer(text):
        try:
            value = json.loads(m.group(1))
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            continue
    # Fall back to the outermost balanced {...} span.
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start : i + 1])
                        if isinstance(value, dict):
                            return value
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    raise AgentError("Agent output did not contain a JSON object")
