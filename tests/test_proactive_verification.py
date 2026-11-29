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
