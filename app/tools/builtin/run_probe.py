"""Execute a Python probe in a disposable project copy, not the Git workspace.

This provides artifact isolation for ordinary probes, not an OS security sandbox.
Run only in the same trusted, isolated task environment used for test execution.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from time import perf_counter
from typing import Callable

from app.tools.builtin.run_command import _terminate_process_tree
from app.workspace.env import build_project_env, resolve_project_python


def resolve_target_python(root: Path, test_command: str | None = None) -> str:
    """Delegate to unified ProjectEnvResolver with strict explicit command check."""
    return resolve_project_python(
        root,
        explicit_command=test_command,
        strict_explicit=True,
    )


def _isolated_copy_function():
    """Try filesystem CoW once; use ordinary copies if unavailable.

    Never hard-link writable files into the original workspace.
    """
    try:
        import fcntl
    except ImportError:
        return shutil.copy2
    supported = sys.platform.startswith("linux")

    def copy_file(src, dst):
        nonlocal supported
        if supported:
            try:
                with open(src, "rb") as source, open(dst, "wb") as target:
                    fcntl.ioctl(target.fileno(), 0x40049409, source.fileno())  # FICLONE
                shutil.copystat(src, dst)
                return dst
            except OSError:
                supported = False
        return shutil.copy2(src, dst)

    return copy_file


DEFAULT_PROBE_IGNORE_PATTERNS: tuple[str, ...] = (
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".pytest_tmp*",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    "node_modules",
    ".mypy_cache",
    ".ruff_cache",
    ".eggs",
    "build",
    "dist",
    "*.egg-info",
)


def _probe_ignore_patterns(exclude_dirs: tuple[str, ...] | list[str] | None = None) -> tuple[str, ...]:
    patterns: list[str] = list(DEFAULT_PROBE_IGNORE_PATTERNS)
    env_raw = os.environ.get("AGENTIC_SWE_PROBE_EXCLUDE_DIRS", "")
    for item in env_raw.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in patterns:
            patterns.append(cleaned)
    for item in exclude_dirs or ():
        cleaned = str(item).strip()
        if cleaned and cleaned not in patterns:
            patterns.append(cleaned)
    return tuple(patterns)


def run_probe(repo_path: str, *, code: str, timeout_sec: int = 30,
              test_command: str | None = None,
              cancel_check: Callable[[], bool] | None = None,
              exclude_dirs: tuple[str, ...] | list[str] | None = None) -> dict:
    root = Path(repo_path).resolve()
    probe_id = hashlib.sha256(code.encode("utf-8")).hexdigest()
    started = perf_counter()
    data = {"probe_id": probe_id, "command": "python probe:" + probe_id,
            "repo_path": str(root), "exit_code": None, "stdout": "", "stderr": "",
            "assertion_failed": False}
    error = None
    try:
        if not code.strip() or len(code) > 20000 or not 1 <= timeout_sec <= 120:
            raise ValueError("Invalid probe size or timeout")
        target_python = resolve_target_python(root, test_command)
        data["python_executable"] = target_python
        with tempfile.TemporaryDirectory(prefix="agent-probe-") as directory:
            base = Path(directory)
            shadow = base / "project"
            copy_started = perf_counter()
            ignore_patterns = _probe_ignore_patterns(exclude_dirs)
            shutil.copytree(root, shadow, copy_function=_isolated_copy_function(),
                            ignore=shutil.ignore_patterns(*ignore_patterns))
            data["copy_duration_sec"] = round(perf_counter() - copy_started, 4)
            script = base / "probe.py"
            script.write_text(code, encoding="utf-8")
            # Prefer this generation's source over editable installs pointing elsewhere.
            env = build_project_env(root, explicit_command=test_command, target_python=target_python)
            env["PYTHONPATH"] = os.pathsep.join([str(shadow), str(shadow / "src")])
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(base)
            popen_kwargs: dict = {
                "cwd": shadow,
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
            proc = subprocess.Popen([target_python, str(script)], **popen_kwargs)
            out_buf: list[str] = []
            err_buf: list[str] = []

            def _drain(stream, bucket):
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
            cancelled = False
            timed_out = False
            while proc.poll() is None:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    _terminate_process_tree(proc)
                    break
                if perf_counter() >= deadline:
                    timed_out = True
                    _terminate_process_tree(proc)
                    break
                time.sleep(0.05)
            join_timeout = 0.3 if (timed_out or cancelled) else 5.0
            t_out.join(timeout=join_timeout)
            t_err.join(timeout=join_timeout)
            stdout_text = "".join(out_buf)
            stderr_text = "".join(err_buf)
            if cancelled:
                data.update(stdout=stdout_text, stderr=stderr_text, cancelled=True)
                error = {"type": "cancelled", "message": "Probe cancelled by user."}
            elif timed_out:
                data.update(stdout=stdout_text, stderr=stderr_text)
                error = {"type": "timeout", "message": "Probe timed out."}
            else:
                rc = proc.returncode
                data.update(exit_code=rc, stdout=stdout_text, stderr=stderr_text,
                            assertion_failed=rc != 0 and any(
                                line.startswith("AssertionError") for line in stderr_text.splitlines()))
                if rc != 0:
                    error = {"type": "probe_failure", "message": "Probe exited nonzero; inspect observation."}
    except subprocess.TimeoutExpired as exc:
        def decode(value):
            return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
        data.update(stdout=decode(exc.stdout), stderr=decode(exc.stderr))
        error = {"type": "timeout", "message": "Probe timed out."}
    except (OSError, ValueError, shutil.Error) as exc:
        error = {"type": "probe_execution_error", "message": str(exc)}
    data["duration_sec"] = round(perf_counter() - started, 4)
    return {"ok": data["exit_code"] == 0 and error is None, "tool_name": "run_probe",
            "summary": "Probe " + probe_id[:12] + (" completed; inspect verification evidence." if error is None else ": " + error["message"]),
            "data": data, "error": error}
