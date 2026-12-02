"""Clean product configuration for the general-purpose Coding Agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.llm.config import LLMConfig
from app.tools.permissions import ApprovalMode


@dataclass
class AgentConfig:
    """Product-facing runtime configuration (no historical experiment switches)."""

    max_turns: int = 32
    wall_clock_budget_sec: float | None = None
    approval_mode: ApprovalMode = "ask"
    max_tool_output_chars: int = 8000
    default_command_timeout_sec: int = 60
    enable_proactive_verification: bool = True
    enable_autonomous_convergence: bool = True
    explicit_test_command: str | None = None
    probe_exclude_dirs: tuple[str, ...] = ()
    llm: LLMConfig = field(default_factory=LLMConfig)

    @classmethod
    def from_env(
        cls,
        *,
        env_root: str | Path | None = None,
        max_turns: int = 32,
        wall_clock_budget_sec: float | None = None,
        approval_mode: ApprovalMode = "ask",
        explicit_test_command: str | None = None,
        probe_exclude_dirs: tuple[str, ...] | list[str] | None = None,
    ) -> "AgentConfig":
        """Build an AgentConfig using environment variables (and optional .env file)."""
        if env_root is not None:
            LLMConfig.load_env_file(env_root)
        llm = LLMConfig(
            model=LLMConfig().model,
            max_iterations=max_turns,
            timeout_sec=180.0,
            client_max_retries=1,
            max_output_tokens=16000,
            compaction_mode="rules",
        )
        import os

        env_model = os.environ.get(llm.model_env, "").strip()
        if env_model:
            llm.model = env_model
        env_ctx = os.environ.get(llm.context_window_env, "").strip()
        if env_ctx.isdigit() and int(env_ctx) > 0:
            llm.context_window_tokens = int(env_ctx)
        excludes: list[str] = []
        for item in os.environ.get("AGENTIC_SWE_PROBE_EXCLUDE_DIRS", "").split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in excludes:
                excludes.append(cleaned)
        for item in probe_exclude_dirs or ():
            cleaned = str(item).strip()
            if cleaned and cleaned not in excludes:
                excludes.append(cleaned)
        return cls(
            max_turns=max_turns,
            wall_clock_budget_sec=wall_clock_budget_sec,
            approval_mode=approval_mode,
            explicit_test_command=explicit_test_command,
            probe_exclude_dirs=tuple(excludes),
            llm=llm,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_turns": self.max_turns,
            "wall_clock_budget_sec": self.wall_clock_budget_sec,
            "approval_mode": self.approval_mode,
            "max_tool_output_chars": self.max_tool_output_chars,
            "default_command_timeout_sec": self.default_command_timeout_sec,
            "enable_proactive_verification": self.enable_proactive_verification,
            "enable_autonomous_convergence": self.enable_autonomous_convergence,
            "explicit_test_command": self.explicit_test_command,
            "llm": self.llm.model_dump(mode="json"),
        }
