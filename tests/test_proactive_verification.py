import json
import sys

import pytest

from app.agent.llm_agent import LLMCodeAgent
from app.llm.config import LLMConfig
from app.core.policy_config import PolicyConfig
from app.core.state import AgentState
from app.tools.builtin.run_probe import run_probe
from app.tools.policy import ToolPolicy
from app.tools.router import build_tools_for_state
from app.verification.test_feedback import record_test_evidence


def test_probe_disabled_by_default():
    assert not PolicyConfig(policy_id="test", description="test").enable_proactive_verification
    for weak in (False, True):
        state = AgentState(phase="verify", weak_constraints=weak)
        assert "run_probe" not in {t["name"] for t in build_tools_for_state(state)}
        assert ToolPolicy().validate(state=state, tool_name="run_probe", tool_input={"code": "pass"})


def test_probe_permissions():
    for phase in ("reproduce", "localize", "patch", "verify"):
        state = AgentState(phase=phase, enable_proactive_verification=True)
        assert "run_probe" in {t["name"] for t in build_tools_for_state(state)}
        assert ToolPolicy().validate(state=state, tool_name="run_probe", tool_input={"code": "pass"}) is None


def test_probe_copy_and_observation(tmp_path):
    (tmp_path / "example_module.py").write_text("value = 42", encoding="utf-8")
    result = run_probe(str(tmp_path), code="from example_module import value\nassert value == 42\nfrom pathlib import Path\nPath('artifact').write_text('test')")
    assert result["ok"], result
    assert not (tmp_path / "artifact").exists()
    failed = run_probe(str(tmp_path), code="from example_module import value\nassert value == 43")
    assert failed["data"]["assertion_failed"]
    state = AgentState(verification_strength="full", workspace_generation=1)
    obs = record_test_evidence(state, failed, scope="probe", generation=1)
    assert obs["exit_code"] != 0
    assert obs["scope"] == "probe"
    assert state.verification_strength == "full"
    assert state.workspace_generation == 1


def test_probe_respects_strict_budget_escalation():
    for phase in ("reproduce", "localize", "patch", "verify"):
        state = AgentState(phase=phase, enable_proactive_verification=True,
                           budget_escalation_active=True)
        assert "run_probe" not in {t["name"] for t in build_tools_for_state(state)}
        error = ToolPolicy().validate(state=state, tool_name="run_probe", tool_input={"code": "pass"})
        assert error is not None
        assert "Budget escalation" in error["error"]["message"]
        state.weak_constraints = True
        assert "run_probe" in {t["name"] for t in build_tools_for_state(state)}
        assert ToolPolicy().validate(state=state, tool_name="run_probe", tool_input={"code": "pass"}) is None


class ScriptedProbeClient:
    def __init__(self, actions):
        self.actions = actions
        self.prompts = []
        self.tool_names = []

    def create_message(self, *, system_prompt, messages, tools):
        i = len(self.prompts)
        self.prompts.append(system_prompt)
        names = {tool["name"] for tool in tools}
        self.tool_names.append(names)
        assert i < len(self.actions), "Agent did not stop when scripted model stopped"
        name, inputs = self.actions[i]
        if name is None:
            return {"content": [{"type": "text", "text": inputs}]}
        assert name in names, f"{name} not available: {names}"
        return {"content": [{"type": "tool_use", "id": f"tool_{i}", "name": name, "input": inputs}]}


@pytest.mark.parametrize("enabled,guidance,repair_probe", [
    (False, False, False),  # A
    (True, False, True),    # B
    (True, True, True),     # C
    (True, True, False),    # unresolved erroneous assertion must not block completion
    (False, True, False),  # guidance cannot expose disabled capability
])
def test_proactive_agent_loop(tmp_path, enabled, guidance, repair_probe):
    repo_root = tmp_path / "repo_root"
    project = repo_root / "benchmarks" / "repos" / "demo_repo"
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    write(project / "demo_pkg" / "__init__.py", "")
    write(project / "demo_pkg" / "app.py", "def value():\n    return 0\n\ndef boundary():\n    return 0\n")
    write(project / "tests" / "test_app.py",
          "from demo_pkg.app import value\n\ndef test_value():\n    assert value() == 1\n")
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    write(task_path, json.dumps({
        "task_id": "task_demo", "repo_name": "demo_repo", "repo_path": "benchmarks/repos/demo_repo",
        "issue_title": "demo issue", "issue_text": "Correct value and boundary behavior.",
        "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
        "success_criteria": "tests pass", "difficulty": "easy", "tags": ["demo"],
        "target_files_hint": ["demo_pkg/app.py"], "source_type": "semi_real", "metadata": {},
    }))
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"
    write(policy_path, json.dumps({
        "policy_id": "llm_demo", "description": "demo", "agent_type": "llm",
        "reflection_mode": "evidence", "harness_mode": "strict",
        "llm_provider": "openai_compatible",
        "enable_proactive_verification": enabled,
        "enable_proactive_verification_prompt": guidance,
    }))
    first_patch = "def value():\n    return 1\n\ndef boundary():\n    return 0\n"
    actions = [
        ("run_tests", {"timeout_sec": 30}),
        ("read_file", {"relative_path": "demo_pkg/app.py"}),
        ("write_file", {"relative_path": "demo_pkg/app.py", "content": first_patch}),
    ]
    if enabled:
        code = "from demo_pkg.app import boundary\nassert boundary() == " + ("1" if repair_probe else "99")
        actions.append(("run_probe", {"code": code}))
        if repair_probe:
            actions.extend([
                ("write_file", {"relative_path": "demo_pkg/app.py", "content": first_patch.replace("return 0", "return 1")}),
                ("run_probe", {"code": code}),
            ])
        actions.append((None, "Visible tests pass; the probe was repaired." if repair_probe else
                        "Visible tests pass; the probe used an incorrect expected value."))
    client = ScriptedProbeClient(actions)
    agent = LLMCodeAgent(llm_config=LLMConfig(model="fake-model", max_iterations=12), client=client)
    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)
    result = output["result"]
    stats = result["tool_stats"]
    assert result["final_status"] == "success"
    assert stats["enable_proactive_verification"] == enabled
    assert stats["enable_proactive_verification_prompt"] == (enabled and guidance)
    assert all(("Existing tests passing is not proof" in prompt) == (enabled and guidance) for prompt in client.prompts)
    assert stats["workspace_generation"] == (2 if enabled and repair_probe else 1)
    assert stats["verified_generation"] == stats["workspace_generation"]
    assert result["post_test_exit_code"] == 0
    steps = output["trace"]["steps"]
    probes = [step["tool_metrics"] for step in steps
              if step["action_type"] == "test_evidence" and step["tool_input"].get("source") == "agent_probe"]
    if not enabled:
        assert all("run_probe" not in names for names in client.tool_names)
        assert not probes
        assert any(step["action_type"] == "auto_finalize" for step in steps)
    else:
        assert len(client.prompts) == len(actions)
        assert probes[0]["assertion_failed"]
        assert probes[0]["workspace_generation"] == 1
        assert probes[0]["unresolved_probes"]
        assert not any(step["action_type"] == "auto_finalize" for step in steps)
        if repair_probe:
            assert len(probes) == 2
            assert probes[1]["probe_id"] == probes[0]["probe_id"]
            assert probes[1]["workspace_generation"] == 2
            assert probes[1]["exit_code"] == 0
            assert stats["unresolved_probes"] == {}
        else:
            assert len(probes) == 1
            assert stats["unresolved_probes"] == {probes[0]["probe_id"]: 1}
