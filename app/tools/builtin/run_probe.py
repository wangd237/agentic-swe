"""Execute a Python probe in a disposable project copy, not the Git workspace.

This provides artifact isolation for ordinary probes, not an OS security sandbox.
Run only in the same trusted, isolated task environment used for test execution.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from time import perf_counter


def resolve_target_python(root: Path, test_command: str | None = None) -> str:
    """Resolve an explicit Python command without dereferencing venv symlinks."""
    if test_command:
        try:
            tokens = shlex.split(test_command, posix=os.name != "nt")
        except ValueError:
            tokens = []
        if tokens:
            token = tokens[0].strip('"').strip("'")
            if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", Path(token).name, re.I):
                candidate = Path(token)
                if candidate.is_absolute() or candidate.parent != Path("."):
                    candidate = root / candidate
                    if candidate.is_file() and os.access(candidate, os.X_OK):
                        return str(candidate.absolute())
                    raise ValueError(f"Configured Python is unavailable: {candidate}")
                search_path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
                found = shutil.which(token, path=search_path)
                if found:
                    return found
                raise ValueError(f"Configured Python is unavailable: {token}")
    environments = [root / ".venv", root / "venv"]
    if os.environ.get("VIRTUAL_ENV"):
        environments.append(Path(os.environ["VIRTUAL_ENV"]))
    for environment in environments:
        for relative in ("bin/python", "Scripts/python.exe"):
            candidate = environment / relative
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.absolute())
    return sys.executable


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


def run_probe(repo_path: str, *, code: str, timeout_sec: int = 30,
              test_command: str | None = None) -> dict:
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
            shutil.copytree(root, shadow, copy_function=_isolated_copy_function(), ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".pytest_cache", ".venv", "venv", ".tox", ".nox", "node_modules",
                ".mypy_cache", ".ruff_cache", ".eggs"))
            data["copy_duration_sec"] = round(perf_counter() - copy_started, 4)
            script = base / "probe.py"
            script.write_text(code, encoding="utf-8")
            # Prefer this generation's source over editable installs pointing elsewhere.
            env = {k: v for k, v in os.environ.items() if not any(
                word in k.upper() for word in ("TOKEN", "SECRET", "API_KEY", "PASSWORD"))}
            env["PYTHONPATH"] = os.pathsep.join([str(shadow), str(shadow / "src")])
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            path_key = "Path" if os.name == "nt" else "PATH"
            env[path_key] = os.pathsep.join([str(Path(target_python).parent), env.get(path_key, "")])
            env["TMPDIR"] = env["TEMP"] = env["TMP"] = str(base)
            completed = subprocess.run(
                [target_python, str(script)], cwd=shadow, env=env,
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
            "summary": "Probe " + probe_id[:12] + (" completed; inspect verification evidence." if error is None else ": " + error["message"]),
            "data": data, "error": error}
