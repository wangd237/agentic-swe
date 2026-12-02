"""Run benchmark tasks through the single unified product AgentLoop.

Evaluation-specific artifact formatting and verification checks live strictly in
this adapter so benchmark constraints never leak into the product AgentLoop.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.agent.loop import AgentLoop
from app.core.config import AgentConfig
from app.core.policy_config import load_policy_config
from app.llm.config import LLMConfig
from app.llm.prompts import build_general_system_prompt
from app.runtime.git_workspace import run_git
from app.runtime.harness import build_run_paths, copy_repo_to_workspace, next_run_id
from app.runtime.logger import write_json
from app.schemas.task_schema import Task, load_task
from app.session.session import Session
from app.tools.builtin.run_command import run_command
from app.verification.test_feedback import is_non_product_signal, record_test_evidence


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


def _stage_untracked_agent_files_for_git_diff(workspace_dir: Path, changed_files: list[str]) -> None:
    """Use `git add -N` (intent-to-add) so `git diff initial --` includes newly created files."""
    if not changed_files or not (workspace_dir / ".git").exists():
        return
    for rel in changed_files:
        target = workspace_dir / rel
        if target.is_file():
            run_git(workspace_dir, ["add", "-N", "--", rel])


def run_benchmark_task(
    *,
    task_path: str | Path,
    repo_root: str | Path,
    policy_path: str | Path | None = None,
    client: Any | None = None,
    copy_fn: Any | None = None,
    llm_config: LLMConfig | None = None,
) -> dict[str, Any]:
    """Execute a benchmark task in an isolated workspace copy using the product AgentLoop."""
    task_file = Path(task_path).resolve()
    task = load_task(task_file)
    policy = load_policy_config(policy_path)
    LLMConfig.load_env_file(repo_root)
    llm_cfg = llm_config if llm_config is not None else LLMConfig.from_policy(policy)

    root = Path(repo_root).resolve()
    trajectories_root = root / "logs" / "trajectories"
    task_runs_dir = trajectories_root / task.task_id
    run_id = next_run_id(task_runs_dir)
    run_paths = build_run_paths(trajectories_root, task.task_id, run_id)
    run_paths.run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(task_file, run_paths.run_dir / "task.json")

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
    trace_steps: list[dict[str, Any]] = []
    read_files: set[str] = set()

    def _on_event(event: Any) -> None:
        if event.kind == "tool_call":
            if event.data.get("name") == "read_file":
                rp = (event.data.get("input") or {}).get("relative_path")
                if rp:
                    read_files.add(str(rp))
            trace_steps.append(
                {
                    "timestamp": event.timestamp,
                    "kind": "tool_call",
                    "step": event.data.get("step"),
                    "tool_name": event.data.get("name"),
                    "input": event.data.get("input"),
                }
            )
        elif event.kind == "tool_result":
            trace_steps.append(
                {
                    "timestamp": event.timestamp,
                    "kind": "tool_result",
                    "step": event.data.get("step"),
                    "tool_name": event.data.get("name"),
                    "ok": event.data.get("ok"),
                    "summary": event.data.get("summary"),
                }
            )

    session = Session(
        run_paths.workspace_dir,
        config=config,
        session_id=run_id,
        session_dir=run_paths.run_dir,
        on_event=_on_event,
    )
    try:
        system_prompt = (
            build_general_system_prompt(repo_path=str(run_paths.workspace_dir))
            + "\nKeep edits strictly scoped to production source code needed to fix the issue; "
            "do not modify tests, changelogs, or documentation unless explicitly asked."
        )
        loop = AgentLoop(session, client=client, system_prompt=system_prompt)
        turn = loop.run_turn(_build_benchmark_prompt(task))
        _stage_untracked_agent_files_for_git_diff(run_paths.workspace_dir, turn.changed_files)

        # Eval-only post-loop configured test check (never imposed on product AgentLoop)
        patch_applied = bool(turn.changed_files)
        configured_test_passed = False
        configured_test_exit_code: int | None = None
        verification_status = "unknown"
        if patch_applied and task.test_command:
            check = run_command(
                run_paths.workspace_dir,
                command=task.test_command,
                timeout_sec=180,
                env_resolver=session.env_resolver,
            )
            configured_test_exit_code = (check.get("data") or {}).get("exit_code")
            evidence = record_test_evidence(
                session.state,
                check,
                scope="eval_post_check",
                generation=session.workspace.generation,
            )
            if check.get("ok"):
                configured_test_passed = True
                verification_status = "passed"
            elif is_non_product_signal(evidence):
                verification_status = "env_blocked"
            else:
                verification_status = "failed"
        elif patch_applied and not task.test_command:
            configured_test_passed = True
            verification_status = "unknown"
    finally:
        session.close()

    finished_at = datetime.now(timezone.utc).isoformat()
    agent_execution_status = turn.stopped_reason
    final_status = (
        "success"
        if (patch_applied and agent_execution_status == "completed" and configured_test_passed)
        else "failed"
    )

    missing_usage = 0 if (session.total_llm_calls == 0 or session.total_tokens > 0) else session.total_llm_calls
    missing_prompt = 0 if (session.total_llm_calls == 0 or session.prompt_tokens > 0) else session.total_llm_calls

    result_payload = {
        "task_id": task.task_id,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "final_status": final_status,
        "agent_execution_status": agent_execution_status,
        "verification_status": verification_status,
        "patch_applied": patch_applied,
        "changed_files": turn.changed_files,
        "configured_test_passed": configured_test_passed,
        "configured_test_exit_code": configured_test_exit_code,
        "duration_sec": turn.elapsed_sec,
        "tool_stats": {
            "policy_id": policy.policy_id,
            "llm_model": llm_cfg.model,
            "total_tool_calls": session.total_tool_calls,
            "llm_usage": {
                "call_count": session.total_llm_calls,
                "total_tokens": session.total_tokens,
                "prompt_tokens": session.prompt_tokens,
                "missing_usage_count": missing_usage,
                "missing_prompt_usage_count": missing_prompt,
            },
            "convergence_metrics": turn.convergence_metrics,
        },
        "summary": turn.final_text,
    }
    trace_payload = {
        "task_id": task.task_id,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": finished_at,
        "final_status": final_status,
        "total_tool_calls": session.total_tool_calls,
        "read_files": sorted(read_files),
        "changed_files": turn.changed_files,
        "steps": trace_steps,
        "convergence_metrics": turn.convergence_metrics,
    }
    write_json(run_paths.result_json_path, result_payload)
    write_json(run_paths.trace_json_path, trace_payload)
    return {
        "task": task.model_dump(mode="json"),
        "result": result_payload,
        "trace": trace_payload,
        "run_dir": str(run_paths.run_dir),
        "run_paths": {
            "run_dir": str(run_paths.run_dir),
            "workspace_dir": str(run_paths.workspace_dir),
            "result_json_path": str(run_paths.result_json_path),
            "trace_json_path": str(run_paths.trace_json_path),
        },
    }
