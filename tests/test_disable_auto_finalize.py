"""Tests for decoupling disable_auto_finalize from proactive verification (Arm D ablation)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.agent.llm_agent import LLMCodeAgent
from app.core.policy_config import PolicyConfig
from app.core.state import AgentState, LocalizationCandidate
from app.llm.config import LLMConfig
from app.tools.policy import ToolPolicy
from app.tools.router import build_tools_for_state


class ScriptedClient:
    def __init__(self, actions):
        self.actions = actions
        self.prompts: list[str] = []
        self.tool_names: list[set[str]] = []

    def create_message(self, *, system_prompt, messages, tools):
        i = len(self.prompts)
        self.prompts.append(system_prompt)
        names = {tool["name"] for tool in tools}
        self.tool_names.append(names)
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
    write(project / "demo_pkg" / "app.py", "def value():\n    return 0\n\ndef boundary():\n    return 0\n")
    write(project / "demo_pkg" / "other.py", "X = 1\n")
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
                "issue_text": "Correct value and boundary behavior.",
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
        "policy_id": "llm_demo_ablation",
        "description": "ablation demo",
        "agent_type": "llm",
        "reflection_mode": "evidence",
        "harness_mode": "strict",
        "llm_provider": "openai_compatible",
        "enable_proactive_verification": False,
        "enable_proactive_verification_prompt": False,
        "disable_auto_finalize": True,
        **policy_overrides,
    }
    write(policy_path, json.dumps(policy))
    return repo_root, task_path, policy_path


def test_disable_auto_finalize_default_and_permissions_match_arm_b_except_probe() -> None:
    assert PolicyConfig(policy_id="t", description="t").disable_auto_finalize is False

    base_kwargs = dict(
        phase="verify",
        workspace_generation=1,
        diff_observed_generation=1,
        has_reproduction_evidence=True,
        localization_candidates=[LocalizationCandidate(relative_path="demo_pkg/app.py", confidence=0.9)],
    )
    state_d = AgentState(disable_auto_finalize=True, enable_proactive_verification=False, **base_kwargs)
    state_b = AgentState(disable_auto_finalize=True, enable_proactive_verification=True, **base_kwargs)

    tools_d = {t["name"] for t in build_tools_for_state(state_d)}
    tools_b = {t["name"] for t in build_tools_for_state(state_b)}

    assert "run_probe" not in tools_d
    assert tools_b - tools_d == {"run_probe"}
    assert tools_d - tools_b == set()
    for needed in ("read_file", "grep", "search_code", "edit_file", "write_file", "run_tests", "show_diff"):
        assert needed in tools_d

    # run_probe is strictly denied in D
    probe_denied = ToolPolicy().validate(state=state_d, tool_name="run_probe", tool_input={"code": "assert True"})
    assert probe_denied is not None and probe_denied["error"]["type"] == "tool_policy_violation"

    # Existing localization gate still applies in D post-verify continuation
    unlocalized_denied = ToolPolicy().validate(
        state=state_d,
        tool_name="edit_file",
        tool_input={"relative_path": "demo_pkg/other.py", "old_string": "X = 1", "new_string": "X = 2"},
    )
    assert unlocalized_denied is not None and unlocalized_denied["error"]["type"] == "tool_policy_violation"

    # Existing budget escalation still restricts exploration tools in D
    state_d.budget_escalation_active = True
    escalated_tools = {t["name"] for t in build_tools_for_state(state_d)}
    assert "grep" not in escalated_tools
    assert "read_file" not in escalated_tools
    assert "run_probe" not in escalated_tools
    grep_denied = ToolPolicy().validate(state=state_d, tool_name="grep", tool_input={"pattern": "boundary"})
    assert grep_denied is not None and "Budget escalation" in grep_denied["error"]["message"]


def test_arm_d_continues_review_second_edit_reverify_and_stops_autonomously(tmp_path: Path) -> None:
    repo_root, task_path, policy_path = _build_demo_workspace(tmp_path, {"disable_auto_finalize": True})
    first_patch = "def value():\n    return 1\n\ndef boundary():\n    return 0\n"
    second_patch = "def value():\n    return 1\n\ndef boundary():\n    return 1\n"

    actions = [
        ("run_tests", {"timeout_sec": 30}),
        ("read_file", {"relative_path": "demo_pkg/app.py"}),
        ("write_file", {"relative_path": "demo_pkg/app.py", "content": first_patch}),
        # After first_patch passes immediate auto-verification, Arm D must NOT auto-finalize.
        # Attempt calling run_probe -> must be rejected by ToolPolicy; then inspect, edit, and finish.
        ("run_probe", {"code": "assert True"}),
        ("grep", {"pattern": "boundary"}),
        ("read_file", {"relative_path": "demo_pkg/app.py"}),
        ("write_file", {"relative_path": "demo_pkg/app.py", "content": second_patch}),
        (None, "Reviewed boundary case and completed second fix."),
    ]
    client = ScriptedClient(actions)
    agent = LLMCodeAgent(llm_config=LLMConfig(model="fake-model", max_iterations=12), client=client)
    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    result = output["result"]
    stats = result["tool_stats"]
    steps = output["trace"]["steps"]

    assert result["final_status"] == "success"
    assert stats["disable_auto_finalize"] is True
    assert stats["enable_proactive_verification"] is False
    assert stats["enable_proactive_verification_prompt"] is False
    assert stats["workspace_generation"] == 2
    assert stats["verified_generation"] == 2
    assert result["post_test_exit_code"] == 0
    assert len(client.prompts) == len(actions)
    assert all("run_probe" not in names for names in client.tool_names)
    assert all("Existing tests passing is not proof" not in prompt for prompt in client.prompts)
    assert not any(step["action_type"] == "auto_finalize" for step in steps)
    # Confirm run_probe call was blocked by policy
    assert any(
        step.get("tool_name") == "run_probe" and step.get("action_type") == "tool_call"
        and "策略阻止" in (step.get("tool_output_summary") or "")
        for step in steps
    )


def test_arm_d_can_stop_immediately_after_first_pass(tmp_path: Path) -> None:
    repo_root, task_path, policy_path = _build_demo_workspace(tmp_path, {"disable_auto_finalize": True})
    first_patch = "def value():\n    return 1\n\ndef boundary():\n    return 0\n"

    actions = [
        ("run_tests", {"timeout_sec": 30}),
        ("read_file", {"relative_path": "demo_pkg/app.py"}),
        ("write_file", {"relative_path": "demo_pkg/app.py", "content": first_patch}),
        (None, "Tests pass; stopping autonomously."),
    ]
    client = ScriptedClient(actions)
    agent = LLMCodeAgent(llm_config=LLMConfig(model="fake-model", max_iterations=12), client=client)
    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    assert output["result"]["final_status"] == "success"
    assert output["result"]["tool_stats"]["workspace_generation"] == 1
    assert output["result"]["tool_stats"]["verified_generation"] == 1
    assert len(client.prompts) == 4
    assert not any(step["action_type"] == "auto_finalize" for step in output["trace"]["steps"])
