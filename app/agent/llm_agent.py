"""Thin eval compatibility facade delegating to the single unified product AgentLoop."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.agent.base import BaseAgent
from app.eval_adapter.runner import run_benchmark_task
from app.llm.config import DEFAULT_LLM_CONFIG, LLMConfig
from app.runtime.harness import copy_repo_to_workspace


class LLMCodeAgent(BaseAgent):
    """Compatibility wrapper; all execution runs through app.agent.loop.AgentLoop."""

    def __init__(
        self,
        *,
        llm_config: LLMConfig | None = None,
        client: Any | None = None,
    ) -> None:
        self.llm_config = llm_config or DEFAULT_LLM_CONFIG
        self.client = client

    def run(
        self,
        *,
        task_path: str | Path,
        repo_root: str | Path,
        policy_path: str | Path | None = None,
    ) -> dict[str, Any]:
        return run_benchmark_task(
            task_path=task_path,
            repo_root=repo_root,
            policy_path=policy_path,
            client=self.client,
            copy_fn=copy_repo_to_workspace,
            llm_config=self.llm_config if self.llm_config is not DEFAULT_LLM_CONFIG else None,
        )
