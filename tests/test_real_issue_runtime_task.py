import json
import pathlib
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "real_issue_admission"))
from runtime_agent_probe import mounted_public_task  # noqa: E402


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
