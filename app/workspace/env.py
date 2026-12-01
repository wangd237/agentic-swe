"""Project execution environment resolution for arbitrary local repositories."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SENSITIVE_ENV_SUBSTRINGS = (
    "TOKEN",
    "SECRET",
    "API_KEY",
    "PASSWORD",
    "CREDENTIAL",
    "PRIVATE_KEY",
)

COMMON_VENV_DIR_NAMES = (".venv", "venv", ".virtualenv", "env")
_PYTHON_NAME_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", re.I)


def _venv_bin_dir(venv_root: Path) -> Path:
    if os.name == "nt":
        scripts = venv_root / "Scripts"
        if scripts.is_dir():
            return scripts
    return venv_root / "bin"


def _venv_python_path(venv_root: Path) -> Path | None:
    candidates = (
        [venv_root / "Scripts" / "python.exe", venv_root / "bin" / "python"]
        if os.name == "nt"
        else [venv_root / "bin" / "python", venv_root / "bin" / "python3"]
    )
    for candidate in candidates:
        if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return candidate
    return None


def _python_from_explicit_command(
    repo_root: Path,
    command: str | None,
    *,
    strict: bool = False,
) -> str | None:
    if not command or not command.strip():
        return None
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not tokens:
        return None
    first = tokens[0].strip("\"'")
    if not _PYTHON_NAME_RE.fullmatch(Path(first).name):
        return None

    candidate = Path(first)
    if candidate.is_absolute() or candidate.parent != Path("."):
        resolved_candidate = candidate if candidate.is_absolute() else (repo_root / candidate)
        if resolved_candidate.is_file() and (os.name == "nt" or os.access(resolved_candidate, os.X_OK)):
            return str(resolved_candidate.absolute())
        if strict:
            raise ValueError(f"Configured Python is unavailable: {resolved_candidate}")
        return None

    search_path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    found = shutil.which(first, path=search_path)
    if found:
        return found
    if strict:
        raise ValueError(f"Configured Python is unavailable: {first}")
    return None


def find_project_venv(repo_path: str | Path) -> Path | None:
    """Locate a project-local virtualenv directory if present."""
    root = Path(repo_path).resolve()
    for name in COMMON_VENV_DIR_NAMES:
        candidate = root / name
        if candidate.is_dir() and _venv_python_path(candidate) is not None:
            return candidate
    return None


def resolve_project_python(
    repo_path: str | Path,
    *,
    explicit_command: str | None = None,
    base_env: Mapping[str, str] | None = None,
    strict_explicit: bool = False,
) -> str:
    """Resolve the best Python interpreter for a local project without dereferencing venv symlinks.

    Priority:
    1. Explicit Python executable from a configured command.
    2. Project-local virtualenv (.venv / venv / .virtualenv / env).
    3. Active VIRTUAL_ENV or CONDA_PREFIX from environment.
    4. Current sys.executable fallback.
    """
    root = Path(repo_path).resolve()
    from_cmd = _python_from_explicit_command(root, explicit_command, strict=strict_explicit)
    if from_cmd:
        return from_cmd

    venv = find_project_venv(root)
    if venv is not None:
        py = _venv_python_path(venv)
        if py is not None:
            return str(py.absolute())

    env = base_env if base_env is not None else os.environ
    for env_var in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        raw = env.get(env_var, "").strip()
        if not raw:
            continue
        py = _venv_python_path(Path(raw))
        if py is not None:
            return str(py.absolute())
        conda_py = Path(raw) / "python.exe"
        if os.name == "nt" and conda_py.is_file():
            return str(conda_py.absolute())

    return sys.executable


def build_project_env(
    repo_path: str | Path,
    *,
    explicit_command: str | None = None,
    base_env: Mapping[str, str] | None = None,
    target_python: str | None = None,
) -> dict[str, str]:
    """Build a sanitized subprocess environment aligned with the target project."""
    root = Path(repo_path).resolve()
    source_env = base_env if base_env is not None else os.environ
    env = {
        key: value
        for key, value in source_env.items()
        if not any(word in key.upper() for word in SENSITIVE_ENV_SUBSTRINGS)
    }

    path_key = "Path" if (os.name == "nt" and "Path" in env and "PATH" not in env) else "PATH"
    venv = find_project_venv(root)
    if target_python:
        py_dir = str(Path(target_python).parent)
        existing_path = env.get(path_key, "")
        if py_dir not in existing_path.split(os.pathsep):
            env[path_key] = f"{py_dir}{os.pathsep}{existing_path}" if existing_path else py_dir
    elif venv is not None:
        bin_dir = _venv_bin_dir(venv)
        if bin_dir.is_dir():
            existing_path = env.get(path_key, "")
            env[path_key] = (
                f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else str(bin_dir)
            )
            env["VIRTUAL_ENV"] = str(venv)
    else:
        py = _python_from_explicit_command(root, explicit_command, strict=False)
        if py:
            py_dir = str(Path(py).parent)
            existing_path = env.get(path_key, "")
            if py_dir not in existing_path.split(os.pathsep):
                env[path_key] = f"{py_dir}{os.pathsep}{existing_path}" if existing_path else py_dir

    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class ProjectEnvResolver:
    """Caches and exposes target project environment resolution for a workspace."""

    def __init__(
        self,
        repo_path: str | Path,
        *,
        explicit_command: str | None = None,
    ) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.explicit_command = explicit_command

    def python_executable(self, *, strict_explicit: bool = False) -> str:
        return resolve_project_python(
            self.repo_path,
            explicit_command=self.explicit_command,
            strict_explicit=strict_explicit,
        )

    def venv_path(self) -> Path | None:
        return find_project_venv(self.repo_path)

    def subprocess_env(
        self,
        extra: Mapping[str, str] | None = None,
        *,
        target_python: str | None = None,
    ) -> dict[str, str]:
        env = build_project_env(
            self.repo_path,
            explicit_command=self.explicit_command,
            target_python=target_python,
        )
        if extra:
            env.update(extra)
        return env

    def describe(self) -> dict[str, Any]:
        venv = self.venv_path()
        return {
            "repo_path": str(self.repo_path),
            "python_executable": self.python_executable(),
            "venv_path": str(venv) if venv is not None else None,
            "is_git_repo": (self.repo_path / ".git").exists(),
        }
