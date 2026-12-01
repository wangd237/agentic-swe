"""Evaluation entry point delegating to the unified product AgentLoop via eval_adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.eval_adapter.runner import run_benchmark_task
from app.runtime import task_runner


def run_agent(
    task_path: str | Path,
    repo_root: str | Path,
    policy_path: str | Path | None = None,
) -> dict[str, Any]:
    return run_benchmark_task(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
        copy_fn=task_runner.copy_repo_to_workspace,
    )
