"""Run benchmark tasks through the single unified product AgentLoop."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.agent.loop import AgentLoop
from app.core.config import AgentConfig
from app.core.policy_config import load_policy_config
from app.llm.config import LLMConfig
from app.llm.prompts import build_general_system_prompt
from app.runtime.harness import build_run_paths, copy_repo_to_workspace, next_run_id
from app.runtime.logger import write_json
from app.schemas.task_schema import Task, load_task
from app.session.session import Session


def _build_benchmark_prompt(task: Task) -> str:
    parts = [
        f"Task ID: {task.task_id}",
        f"Issue Title: {task.issue_title}",
        f"Issue Description:\n{task.issue_text}",
    ]
    if task.test_command:
        parts.append(f"Configured Test Command: `{task.test_command}`")
    if task.success_criteria:
        parts.append(f"Success Criteria: {task.success_criteria}")
    parts.append(
        "Fix the issue in production source code, verify with the configured test command "
        "(and focused probes if needed), review the diff with show_diff, and summarize your fix."
    )
    return "\n\n".join(parts)


def run_benchmark_task(
    *,
    task_path: str | Path,
    repo_root: str | Path,
    policy_path: str | Path | None = None,
    client: Any | None = None,
    copy_fn: Any | None = None,
) -> dict[str, Any]:
    """Execute a benchmark task in an isolated workspace copy using the product AgentLoop."""
    task = load_task(task_path)
    policy = load_policy_config(policy_path)
    LLMConfig.load_env_file(repo_root)
    llm_cfg = LLMConfig.from_policy(policy)

    root = Path(repo_root).resolve()
    task_runs_dir = root / "logs" / "trajectories" / task.task_id
    run_id = next_run_id(task_runs_dir)
    run_paths = build_run_paths(root, task.task_id, run_id)
    source_repo = (root / task.repo_path).resolve()

    effective_copy = copy_fn or copy_repo_to_workspace
    effective_copy(source_repo, run_paths.workspace_dir)

    config = AgentConfig(
        max_turns=policy.max_steps,
        wall_clock_budget_sec=policy.wall_clock_budget_sec,
        approval_mode="auto",
        enable_proactive_verification=policy.enable_proactive_verification,
        enable_autonomous_convergence=policy.enable_autonomous_convergence,
        explicit_test_command=task.test_command,
        llm=llm_cfg,
    )

    started_at = datetime.now(timezone.utc).isoformat()
    session = Session(
        run_paths.workspace_dir,
        config=config,
        session_id=run_id,
        session_dir=run_paths.run_dir,
    )
    try:
        system_prompt = (
            build_general_system_prompt(repo_path=str(run_paths.workspace_dir))
            + "\nKeep edits strictly scoped to production source code needed to fix the issue; "
            "do not modify tests, changelogs, or documentation unless explicitly asked."
        )
        loop = AgentLoop(session, client=client, system_prompt=system_prompt)
        turn = loop.run_turn(_build_benchmark_prompt(task))
    finally:
        session.close()

    finished_at = datetime.now(timezone.utc).isoformat()
    patch_applied = bool(turn.changed_files)
    final_status = "success" if (patch_applied and turn.stopped_reason == "completed") else "failed"

    result_payload = {
        "task_id": task.task_id,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "final_status": final_status,
        "patch_applied": patch_applied,
        "changed_files": turn.changed_files,
        "duration_sec": turn.elapsed_sec,
        "tool_stats": {
            "policy_id": policy.policy_id,
            "llm_model": llm_cfg.model,
            "total_tool_calls": session.total_tool_calls,
            "llm_usage": {
                "call_count": session.total_llm_calls,
                "total_tokens": session.total_tokens,
                "prompt_tokens": session.prompt_tokens,
            },
            "convergence_metrics": turn.convergence_metrics,
        },
        "summary": turn.final_text,
    }
    write_json(run_paths.result_json_path, result_payload)
    write_json(
        run_paths.trace_json_path,
        {
            "task_id": task.task_id,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "final_status": final_status,
            "total_tool_calls": session.total_tool_calls,
            "changed_files": turn.changed_files,
            "convergence_metrics": turn.convergence_metrics,
        },
    )
    return {
        "result": result_payload,
        "run_dir": str(run_paths.run_dir),
    }
