"""Configuration.

Two layers:

* ``Env`` - process-level config read from environment variables (12-factor):
  where the database and workspace live, which address to bind.
* ``RuntimeSettings`` - behaviour the user tunes from the Settings page (agent
  backend, GitHub project, schedule, guardrails). Defaults come from
  ``GLEANER_*`` environment variables; values saved in the UI are stored in the
  database and take precedence.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLEANER_", env_file=".env", extra="ignore")

    home: Path = Path.home() / ".gleaner"
    db_path: Path | None = None
    workspace_dir: Path | None = None
    guide_path: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "INFO"

    @field_validator("home", "db_path", "workspace_dir", "guide_path", mode="before")
    @classmethod
    def _blank_is_unset(cls, v, info):
        # A blank GLEANER_HOME= must not silently mean "the current directory".
        if isinstance(v, str) and not v.strip():
            return Path.home() / ".gleaner" if info.field_name == "home" else None
        return v

    # Runtime-setting defaults (overridable in the UI).
    agent_backend: str = "claude-code"
    claude_model: str = ""
    claude_plan_budget_usd: float = 1.0
    claude_code_budget_usd: float = 5.0
    claude_allowed_bash: str = (
        "Bash(git status:*),Bash(git diff:*),Bash(git log:*),Bash(ls:*),"
        "Bash(pytest:*),Bash(uv run pytest:*),Bash(npm test:*),Bash(make test:*)"
    )
    command_plan: str = ""
    command_code: str = ""
    project_owner: str = ""
    project_number: int = 0
    repos: str = ""
    interval_minutes: int = 30
    scheduler_enabled: bool = True
    dry_run: bool = False
    allow_prs: bool = True
    max_actions_per_cycle: int = 10
    max_prs_per_cycle: int = 1
    review_board_without_notes: bool = False
    planner_lookups: bool = True
    approval_mode: str = "always"
    reviewer_enabled: bool = True
    review_prs: bool = True
    repo_context_enabled: bool = True

    @property
    def resolved_db_path(self) -> Path:
        return self.db_path or (self.home / "gleaner.db")

    @property
    def resolved_workspace_dir(self) -> Path:
        return self.workspace_dir or (self.home / "workspace")

    @property
    def resolved_guide_path(self) -> Path:
        return (self.guide_path or (self.home / "GUIDE.md")).expanduser()


def get_env() -> Env:
    return Env()


@dataclass
class RuntimeSettings:
    agent_backend: str = "claude-code"  # "claude-code" | "command"
    claude_model: str = ""  # empty = Claude Code's configured default
    claude_plan_budget_usd: float = 1.0
    claude_code_budget_usd: float = 5.0
    claude_allowed_bash: str = ""
    command_plan: str = ""
    command_code: str = ""
    project_owner: str = ""
    project_number: int = 0
    repos: str = ""  # comma-separated owner/name allowlist
    interval_minutes: int = 30
    scheduler_enabled: bool = True
    dry_run: bool = False  # approved actions are recorded but not sent to GitHub
    allow_prs: bool = True
    max_actions_per_cycle: int = 10
    max_prs_per_cycle: int = 1
    review_board_without_notes: bool = False
    planner_lookups: bool = True  # planner may ask Gleaner to fetch items in full
    # "always": every plan waits for you. "auto_when_clean": run without asking
    # when the reviewer approves every action and raises nothing. "never": run
    # immediately (actions the reviewer marks "drop" are skipped).
    approval_mode: str = "always"
    reviewer_enabled: bool = True  # independent critique of each plan
    review_prs: bool = True  # reviewer reads each PR diff before it's pushed
    repo_context_enabled: bool = True  # give agents each repo's description + README opening
    extra: dict = field(default_factory=dict)

    @property
    def repo_list(self) -> list[str]:
        return [r.strip() for r in self.repos.replace("\n", ",").split(",") if r.strip()]

    @property
    def project_configured(self) -> bool:
        return bool(self.project_owner and self.project_number)

    @classmethod
    def keys(cls) -> list[str]:
        return [f.name for f in fields(cls) if f.name != "extra"]

    @classmethod
    def from_sources(cls, env: Env, stored: dict[str, str]) -> RuntimeSettings:
        values: dict = {}
        for f in fields(cls):
            if f.name == "extra":
                continue
            raw = stored.get(f.name, getattr(env, f.name, None))
            values[f.name] = _coerce(f.type, raw, getattr(cls, f.name, None))
        return cls(**values)


def _coerce(type_name, raw, default):
    if raw is None:
        return default
    t = type_name if isinstance(type_name, str) else getattr(type_name, "__name__", "")
    if t == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if t == "int":
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default
    if t == "float":
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default
    return str(raw)
