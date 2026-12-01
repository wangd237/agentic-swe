import json
import pathlib
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "real_issue_admission"))
from runtime_agent_probe import mounted_public_task, resolve_agent_test_command  # noqa: E402


def test_frozen_public_task_is_passed_unchanged_except_source_mount():
    for name in ("real_full_trio_3261", "real_full_fsspec_2456"):
        public = json.loads((ROOT / "benchmarks" / "tasks" / "real_issue_full_v1" / f"{name}.json").read_text(encoding="utf-8"))
        mounted = mounted_public_task(public, public["test_command"])
        assert mounted["task_id"] == name
        assert mounted["metadata"] == public["metadata"]
        assert {key: value for key, value in mounted.items() if key != "repo_path"} == {
            key: value for key, value in public.items() if key != "repo_path"
        }
        assert mounted["repo_path"] == "source"


def test_anyio_command_omits_duplicate_plugin_when_anyio_installed():
    public_cmd = "python -m pytest -q tests/streams/test_admission_visible.py"
    frozen = json.loads(
        (ROOT / "benchmarks" / "tasks" / "real_issue_full_v1" / "real_full_anyio_1391.json").read_text(encoding="utf-8")
    )
    cmd_installed, allowed_installed = resolve_agent_test_command(
        "agronholm/anyio",
        public_cmd,
        "anyio==4.16.0\npytest==9.2.0\n",
    )
    assert cmd_installed == public_cmd
    assert "-p anyio.pytest_plugin" not in cmd_installed
    assert frozen["test_command"] in allowed_installed

    cmd_missing, allowed_missing = resolve_agent_test_command(
        "agronholm/anyio",
        public_cmd,
        "pytest==9.2.0\n",
    )
    assert cmd_missing == "python -m pytest -p anyio.pytest_plugin -q tests/streams/test_admission_visible.py"
    assert frozen["test_command"] in allowed_missing


def test_pydantic_command_rewrite_preserved():
    cmd, allowed = resolve_agent_test_command(
        "pydantic/pydantic",
        "python -m pytest -q tests/test_admission_visible.py",
        "pytest==9.2.0\n",
    )
    assert cmd == "/usr/local/bin/python -m pytest -o addopts= -q tests/test_admission_visible.py"
    assert cmd in allowed
