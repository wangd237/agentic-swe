"""Tests for weak-constraint autonomous convergence monitor and LLMCodeAgent integration."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.agent.convergence import (
    AUTONOMOUS_CONVERGENCE_SYSTEM_GUIDANCE,
    AutonomousConvergenceMonitor,
)
from app.agent.llm_agent import LLMCodeAgent
from app.core.policy_config import PolicyConfig
from app.llm.config import LLMConfig
from app.tools.definitions import build_tool_definitions


class ScriptedClient:
    def __init__(self, actions):
        self.actions = actions
        self.prompts: list[str] = []
        self.messages_seen: list[list[dict]] = []

    def create_message(self, *, system_prompt, messages, tools):
        i = len(self.prompts)
        self.prompts.append(system_prompt)
        self.messages_seen.append(json.loads(json.dumps(messages)))
        assert i < len(self.actions), f"Unexpected extra model turn {i}; actions exhausted"
        name, inputs = self.actions[i]
        if name is None:
            return {"content": [{"type": "text", "text": inputs}]}
        return {"content": [{"type": "tool_use", "id": f"tool_{i}", "name": name, "input": inputs}]}


def _build_demo_workspace(tmp_path: Path, policy_overrides: dict) -> tuple[Path, Path, Path]:
    repo_root = tmp_path / "repo_root"
    project = repo_root / "benchmarks" / "repos" / "demo_repo"

    def write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    write(project / "demo_pkg" / "__init__.py", "")
    write(project / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    write(
        project / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\ndef test_value():\n    assert value() == 1\n",
    )
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    write(
        task_path,
        json.dumps(
            {
                "task_id": "task_demo",
                "repo_name": "demo_repo",
                "repo_path": "benchmarks/repos/demo_repo",
                "issue_title": "demo issue",
                "issue_text": "Return 1 from value().",
                "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
                "success_criteria": "tests pass",
                "difficulty": "easy",
                "tags": ["demo"],
                "target_files_hint": ["demo_pkg/app.py"],
                "source_type": "semi_real",
                "metadata": {},
            }
        ),
    )
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"
    policy = {
        "policy_id": "llm_convergence_demo",
        "description": "autonomous convergence demo",
        "agent_type": "llm",
        "reflection_mode": "evidence",
        "harness_mode": "weak",
        "llm_provider": "openai_compatible",
        "enable_proactive_verification": True,
        "enable_proactive_verification_prompt": False,
        "disable_auto_finalize": True,
        "enable_autonomous_convergence": True,
        **policy_overrides,
    }
    write(policy_path, json.dumps(policy))
    return repo_root, task_path, policy_path


def test_policy_default_off_and_run_probe_timeout_schema_description() -> None:
    assert PolicyConfig(policy_id="t", description="t").enable_autonomous_convergence is False
    probe_def = next(d for d in build_tool_definitions() if d["name"] == "run_probe")
    timeout_schema = probe_def["input_schema"]["properties"]["timeout_sec"]
    assert timeout_schema["maximum"] == 120
    assert "120" in timeout_schema["description"]


def test_monitor_state_line_and_post_repro_checkpoint() -> None:
    mon = AutonomousConvergenceMonitor(max_iterations=12, post_repro_explore_threshold=3)
    for turn in range(2):
        line, cps = mon.observe_turn(
            iteration_index=turn,
            workspace_generation=0,
            has_reproduction_evidence=True,
            modified_files=[],
            last_full_verified_generation=None,
            last_full_verified_exit_code=None,
            unresolved_probes_count=0,
            turn_had_write=False,
            turn_probe_outcomes=[],
        )
        assert f"turn={turn + 1}/12" in line
        assert "configured_test=NOT_RUN" in line
        assert cps == []

    line3, cps3 = mon.observe_turn(
        iteration_index=2,
        workspace_generation=0,
        has_reproduction_evidence=True,
        modified_files=[],
        last_full_verified_generation=None,
        last_full_verified_exit_code=None,
        unresolved_probes_count=0,
        turn_had_write=False,
        turn_probe_outcomes=[],
    )
    assert "turn=3/12 (remaining=9)" in line3
    assert [c["kind"] for c in cps3] == ["post_repro_checkpoint"]

    # Does not re-fire once already triggered
    _, cps4 = mon.observe_turn(
        iteration_index=3,
        workspace_generation=0,
        has_reproduction_evidence=True,
        modified_files=[],
        last_full_verified_generation=None,
        last_full_verified_exit_code=None,
        unresolved_probes_count=0,
        turn_had_write=False,
        turn_probe_outcomes=[],
    )
    assert cps4 == []


def test_monitor_post_patch_checkpoint_respects_regression_discovery_and_budget_guard() -> None:
    mon = AutonomousConvergenceMonitor(
        max_iterations=10,
        post_patch_idle_threshold=3,
        budget_guard_remaining_threshold=3,
    )
    # Turn 1: patch written + test passes (turn_had_write=True resets idle)
    line1, cps1 = mon.observe_turn(
        iteration_index=0,
        workspace_generation=1,
        has_reproduction_evidence=True,
        modified_files=["pkg/a.py"],
        last_full_verified_generation=1,
        last_full_verified_exit_code=0,
        unresolved_probes_count=0,
        turn_had_write=True,
        turn_probe_outcomes=[],
    )
    assert "configured_test=PASS" in line1
    assert cps1 == []
    assert mon.last_verified_good_gen == 1

    # Turn 2: probe passes (idle=1)
    _, cps2 = mon.observe_turn(
        iteration_index=1,
        workspace_generation=1,
        has_reproduction_evidence=True,
        modified_files=["pkg/a.py"],
        last_full_verified_generation=1,
        last_full_verified_exit_code=0,
        unresolved_probes_count=0,
        turn_had_write=False,
        turn_probe_outcomes=[(True, False)],
    )
    assert cps2 == []

    # Turn 3: probe FAILS (discovers real regression like BytesIO!) -> resets idle to 0
    _, cps3 = mon.observe_turn(
        iteration_index=2,
        workspace_generation=1,
        has_reproduction_evidence=True,
        modified_files=["pkg/a.py"],
        last_full_verified_generation=1,
        last_full_verified_exit_code=0,
        unresolved_probes_count=0,
        turn_had_write=False,
        turn_probe_outcomes=[(False, True)],
    )
    assert cps3 == []
    assert mon.post_patch_idle_turns == 0

    # Turns 4, 5, 6: 3 consecutive idle/passing turns -> triggers post_patch_checkpoint on turn 6
    for idx in (3, 4):
        _, cps = mon.observe_turn(
            iteration_index=idx,
            workspace_generation=1,
            has_reproduction_evidence=True,
            modified_files=["pkg/a.py"],
            last_full_verified_generation=1,
            last_full_verified_exit_code=0,
            unresolved_probes_count=0,
            turn_had_write=False,
            turn_probe_outcomes=[(True, False)],
        )
        assert cps == []

    _, cps6 = mon.observe_turn(
        iteration_index=5,
        workspace_generation=1,
        has_reproduction_evidence=True,
        modified_files=["pkg/a.py"],
        last_full_verified_generation=1,
        last_full_verified_exit_code=0,
        unresolved_probes_count=0,
        turn_had_write=False,
        turn_probe_outcomes=[(True, False)],
    )
    assert [c["kind"] for c in cps6] == ["post_patch_checkpoint"]

    # Turn 7: remaining = 3 <= budget_guard_remaining_threshold -> triggers verified_state_guard
    _, cps7 = mon.observe_turn(
        iteration_index=6,
        workspace_generation=1,
        has_reproduction_evidence=True,
        modified_files=["pkg/a.py"],
        last_full_verified_generation=1,
        last_full_verified_exit_code=0,
        unresolved_probes_count=0,
        turn_had_write=False,
        turn_probe_outcomes=[],
    )
    assert [c["kind"] for c in cps7] == ["verified_state_guard"]


def test_llm_agent_autonomous_convergence_end_to_end(tmp_path: Path) -> None:
    repo_root, task_path, policy_path = _build_demo_workspace(tmp_path, {})
    actions = [
        ("run_tests", {}),
        ("read_file", {"relative_path": "demo_pkg/app.py"}),
        ("edit_file", {"relative_path": "demo_pkg/app.py", "old_string": "return 0", "new_string": "return 1"}),
        ("run_tests", {}),
        ("run_probe", {"code": "from demo_pkg.app import value\nassert value() == 1\n"}),
        ("show_diff", {}),
        (None, "Done after convergence checkpoint."),
    ]
    client = ScriptedClient(actions)
    agent = LLMCodeAgent(
        llm_config=LLMConfig(provider="openai_compatible", model="mock", max_iterations=12),
        client=client,
    )
    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )
    result = output["result"]
    stats = result["tool_stats"]
    assert result["final_status"] == "success"
    assert stats["enable_autonomous_convergence"] is True
    assert AUTONOMOUS_CONVERGENCE_SYSTEM_GUIDANCE.strip() in client.prompts[0]

    # Verify [STATE] line was injected into model-visible tool results
    last_turn_msgs = client.messages_seen[-1]
    tool_result_texts = [
        blk["content"]
        for m in last_turn_msgs
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        for blk in m["content"]
        if blk.get("type") == "tool_result"
    ]
    assert any("[STATE] turn=1/12" in t for t in tool_result_texts)
    assert any("[CONVERGENCE_CHECKPOINT]" in t for t in tool_result_texts)

    # Verify convergence metrics & trace recording
    cmetrics = stats["convergence_metrics"]
    assert cmetrics["last_verified_good_gen"] == 1
    assert cmetrics["probes_passed"] == 0
    assert cmetrics["unknown_probes"] == 1
    metrics_path = next((repo_root / "logs" / "trajectories").rglob("metrics.jsonl"))
    metrics = [json.loads(line) for line in metrics_path.read_text(encoding="utf-8").splitlines()]
    assert len(metrics) == len(actions)
    assert metrics[-1]["llm_call_count"] == len(actions)
    assert cmetrics["post_patch_checkpoint_count"] == 1
    trace_actions = [s["action_type"] for s in output["trace"]["steps"]]
    assert "post_patch_checkpoint" in trace_actions


def test_llm_agent_autonomous_convergence_disabled_has_no_side_effects(tmp_path: Path) -> None:
    repo_root, task_path, policy_path = _build_demo_workspace(
        tmp_path, {"enable_autonomous_convergence": False}
    )
    actions = [
        ("run_tests", {}),
        ("read_file", {"relative_path": "demo_pkg/app.py"}),
        ("edit_file", {"relative_path": "demo_pkg/app.py", "old_string": "return 0", "new_string": "return 1"}),
        ("run_tests", {}),
        (None, "Done."),
    ]
    client = ScriptedClient(actions)
    agent = LLMCodeAgent(
        llm_config=LLMConfig(provider="openai_compatible", model="mock", max_iterations=12),
        client=client,
    )
    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )
    stats = output["result"]["tool_stats"]
    assert stats["enable_autonomous_convergence"] is False
    assert "convergence_metrics" not in stats
    assert AUTONOMOUS_CONVERGENCE_SYSTEM_GUIDANCE.strip() not in client.prompts[0]
    last_turn_msgs = client.messages_seen[-1]
    tool_result_texts = [
        blk["content"]
        for m in last_turn_msgs
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        for blk in m["content"]
        if blk.get("type") == "tool_result"
    ]
    assert all("[STATE]" not in t for t in tool_result_texts)
