"""Compatibility shim preserving copy_repo_to_workspace hook for external eval containers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.eval_adapter.runner import run_benchmark_task
from app.runtime.harness import copy_repo_to_workspace

__all__ = ["copy_repo_to_workspace", "run_task"]


def run_task(
    *,
    task_path: str | Path,
    repo_root: str | Path,
    policy_path: str | Path | None = None,
) -> dict[str, Any]:
    return run_benchmark_task(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
        copy_fn=copy_repo_to_workspace,
    )
