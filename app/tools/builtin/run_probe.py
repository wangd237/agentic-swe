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
from time import perf_counter


def run_probe(repo_path: str, *, code: str, timeout_sec: int = 30) -> dict:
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
        with tempfile.TemporaryDirectory(prefix="agent-probe-") as directory:
            base = Path(directory)
            shadow = base / "project"
            shutil.copytree(root, shadow, ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".pytest_cache", ".venv", "venv", ".tox", ".nox", "node_modules"))
            script = base / "probe.py"
            script.write_text(code, encoding="utf-8")
            # Prefer this generation's source over editable installs pointing elsewhere.
            env = {k: v for k, v in os.environ.items() if not any(
                word in k.upper() for word in ("TOKEN", "SECRET", "API_KEY", "PASSWORD"))}
            env["PYTHONPATH"] = os.pathsep.join([str(shadow), str(shadow / "src")])
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(base)
            completed = subprocess.run(
                [sys.executable, str(script)], cwd=shadow, env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout_sec, check=False,
            )
            data.update(exit_code=completed.returncode, stdout=completed.stdout,
                        stderr=completed.stderr,
                        assertion_failed=completed.returncode != 0 and any(
                            line.startswith("AssertionError") for line in completed.stderr.splitlines()))
            if completed.returncode != 0:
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
            "summary": "Probe " + probe_id[:12] + (" passed." if error is None else ": " + error["message"]),
            "data": data, "error": error}
