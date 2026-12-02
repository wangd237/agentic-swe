"""General-purpose terminal command tool with permission, timeout, and output management.

Note: Working-directory restriction is a guardrail against accidental changes,
NOT an OS-level security sandbox.
"""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from time import perf_counter
from typing import Any, Callable

from app.tools.builtin.common import resolve_repo_path, resolve_repo_relative_path
from app.tools.permissions import PermissionDecision, PermissionPolicy
from app.workspace.env import ProjectEnvResolver
from app.workspace.local_workspace import LocalWorkspace

DEFAULT_TIMEOUT_SEC = 60
MAX_TIMEOUT_SEC = 600
DEFAULT_MAX_OUTPUT_CHARS = 8000


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate the spawned command and all of its child processes."""
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=3,
            )
            if res.returncode != 0:
                proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1)
    except (OSError, subprocess.SubprocessError):
        pass


def _truncate_and_spill(
    text: str,
    *,
    max_chars: int,
    spill_dir: Path | None,
    label: str,
) -> tuple[str, bool, str | None]:
    if len(text) <= max_chars:
        return text, False, None

    spill_path: str | None = None
    if spill_dir is not None:
        spill_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
        target = spill_dir / f"{label}_{digest}.log"
        target.write_text(text, encoding="utf-8", errors="replace")
        spill_path = str(target)

    half = max(200, max_chars // 2)
    truncated = (
        text[:half]
        + f"\n...<output truncated ({len(text)} chars total"
        + (f"; full log: {spill_path}" if spill_path else "")
        + ")>...\n"
        + text[-half:]
    )
    return truncated, True, spill_path


def run_command(
    repo_path: str | Path,
    *,
    command: str,
    cwd: str | None = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    permission_policy: PermissionPolicy | None = None,
    env_resolver: ProjectEnvResolver | None = None,
    workspace: LocalWorkspace | None = None,
    spill_dir: str | Path | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute a terminal command inside the workspace with guardrails and observation."""
    root = resolve_repo_path(repo_path)
    started = perf_counter()

    if not command or not command.strip():
        return {
            "ok": False,
            "tool_name": "run_command",
            "summary": "空命令不可执行。",
            "data": {"command": command, "exit_code": None},
            "error": {"type": "invalid_argument", "message": "command must not be empty"},
        }

    if not (1 <= timeout_sec <= MAX_TIMEOUT_SEC):
        return {
            "ok": False,
            "tool_name": "run_command",
            "summary": f"timeout_sec 必须在 1..{MAX_TIMEOUT_SEC} 之间。",
            "data": {"command": command, "exit_code": None},
            "error": {"type": "invalid_argument", "message": f"invalid timeout_sec: {timeout_sec}"},
        }

    # Resolve working directory within workspace root
    try:
        work_dir = resolve_repo_relative_path(root, cwd) if cwd else root
        if not work_dir.is_dir():
            raise NotADirectoryError(f"工作目录不是有效目录: {work_dir}")
    except (ValueError, OSError) as exc:
        return {
            "ok": False,
            "tool_name": "run_command",
            "summary": str(exc),
            "data": {"command": command, "cwd": cwd, "exit_code": None, "policy_blocked": True},
            "error": {"type": "policy_blocked", "message": str(exc)},
        }

    # Permission & hard safety check
    if permission_policy is not None:
        auth = permission_policy.authorize("run_command", {"command": command, "cwd": cwd})
        if auth.decision is not PermissionDecision.ALLOW:
            return {
                "ok": False,
                "tool_name": "run_command",
                "summary": f"命令被权限策略拦截: {auth.reason}",
                "data": {
                    "command": command,
                    "cwd": str(work_dir),
                    "exit_code": None,
                    "policy_blocked": True,
                    "hard_boundary": auth.hard_boundary,
                },
                "error": {"type": "policy_blocked", "message": auth.reason},
            }

    resolver = env_resolver or ProjectEnvResolver(root)
    env = resolver.subprocess_env()
    before_tree = workspace.capture_tree_state() if workspace is not None else None
    spill_path_obj = Path(spill_dir) if spill_dir is not None else None

    popen_kwargs: dict[str, Any] = {
        "shell": True,
        "cwd": str(work_dir),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    timed_out = False
    cancelled = False
    stdout_raw = ""
    stderr_raw = ""
    exit_code: int | None = None
    error: dict[str, Any] | None = None

    proc: subprocess.Popen[str] | None = None
    try:
        if cancel_check is not None and cancel_check():
            cancelled = True
            error = {"type": "cancelled", "message": "命令执行已被用户中断。"}
        else:
            proc = subprocess.Popen(command, **popen_kwargs)
            out_buf: list[str] = []
            err_buf: list[str] = []

            def _drain(stream: Any, bucket: list[str]) -> None:
                if stream is None:
                    return
                try:
                    bucket.append(stream.read())
                except OSError:
                    pass

            t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
            t_out.start()
            t_err.start()

            deadline = perf_counter() + timeout_sec
            while proc.poll() is None:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    _terminate_process_tree(proc)
                    error = {"type": "cancelled", "message": "命令执行已被用户中断，已终止进程树。"}
                    break
                if perf_counter() >= deadline:
                    timed_out = True
                    _terminate_process_tree(proc)
                    error = {
                        "type": "timeout",
                        "message": f"命令执行超时（>{timeout_sec}s），已终止进程树。",
                    }
                    break
                time.sleep(0.05)

            join_timeout = 0.3 if (timed_out or cancelled) else 5.0
            t_out.join(timeout=join_timeout)
            t_err.join(timeout=join_timeout)
            stdout_raw = "".join(out_buf)
            stderr_raw = "".join(err_buf)
            if not timed_out and not cancelled:
                exit_code = proc.returncode
    except OSError as exc:
        error = {"type": "execution_error", "message": str(exc)}

    command_changes: dict[str, Any] | None = None
    if workspace is not None and before_tree is not None:
        after_tree = workspace.capture_tree_state()
        change_summary = workspace.record_command_changes(before_tree, after_tree, command=command)
        if change_summary.has_changes():
            command_changes = change_summary.to_dict()

    stdout, stdout_truncated, stdout_spill = _truncate_and_spill(
        stdout_raw,
        max_chars=max_output_chars,
        spill_dir=spill_path_obj,
        label="cmd_stdout",
    )
    stderr, stderr_truncated, stderr_spill = _truncate_and_spill(
        stderr_raw,
        max_chars=max_output_chars,
        spill_dir=spill_path_obj,
        label="cmd_stderr",
    )

    if error is None and exit_code != 0:
        error = {
            "type": "command_failed",
            "message": f"命令返回非零退出码: {exit_code}",
        }

    duration_sec = round(perf_counter() - started, 4)
    ok = error is None and exit_code == 0
    summary = (
        f"命令执行成功 (exit=0, {duration_sec}s)。"
        if ok
        else (
            "命令执行已被中断。"
            if cancelled
            else (
                f"命令执行超时 (>{timeout_sec}s)。"
                if timed_out
                else f"命令执行失败 (exit={exit_code}, {duration_sec}s)。"
            )
        )
    )
    if command_changes:
        total_changed = (
            len(command_changes["created"])
            + len(command_changes["modified"])
            + len(command_changes["deleted"])
        )
        summary += f" 检测到终端修改了 {total_changed} 个文件。"

    return {
        "ok": ok,
        "tool_name": "run_command",
        "summary": summary,
        "data": {
            "command": command,
            "cwd": str(work_dir),
            "repo_path": str(root),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "duration_sec": duration_sec,
            "stdout": stdout,
            "stderr": stderr,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "stdout_spill_path": stdout_spill,
            "stderr_spill_path": stderr_spill,
            "command_changes": command_changes,
            "policy_blocked": False,
        },
        "error": error,
    }
