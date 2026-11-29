from app.core.policy_config import PolicyConfig
from app.core.state import AgentState
from app.tools.policy import ToolPolicy
from app.tools.router import build_tools_for_state
from app.tools.executor import ToolExecutor
from app.verification.test_feedback import record_test_evidence, evidence_message, is_non_product_signal


def observation(state, output, code=1, scope="full", command="pytest -q", error=None, generation=1, repo_path=None):
    if isinstance(output, str) and "pytest" in command and " in 0.01s" not in output:
        output += "\n1 passed in 0.01s" if code == 0 else "\n1 failed in 0.01s"
    return record_test_evidence(state, {
        "ok": code == 0, "data": {"command": command, "exit_code": code, "stdout": output, "repo_path": str(repo_path) if repo_path else None},
        "error": error,
    }, scope=scope, generation=generation)


def test_default_stays_rule_based():
    assert PolicyConfig(policy_id="test", description="test").reflection_mode == "rules"


def test_startup_is_not_evidence_of_product_failure():
    state = AgentState(evidence_reflection=True)
    evidence = observation(state, "ValueError: Plugin already registered under a different name")
    assert is_non_product_signal(evidence)
    assert evidence["collection_completed"] is False
    assert evidence["test_delta"] is None
    assert state.recovery_active
    assert "wrong_hypothesis" not in evidence_message(evidence)


def test_timeout_partial_output_is_not_a_pass():
    state = AgentState(evidence_reflection=True)
    evidence = observation(state, b"tests/test_a.py::test_a PASSED", code=None,
                           error={"type": "timeout"})
    assert evidence["timed_out"]
    assert evidence["test_delta"] is None
    assert is_non_product_signal(evidence)


def test_delta_compares_explicit_outcomes_only(tmp_path):
    state = AgentState(evidence_reflection=True)
    (tmp_path / "test_a.py").write_text("def test_a(): pass")
    observation(state, "FAILED tests/test_a.py::test_a - assert 1\nFAILED tests/test_a.py::test_c", repo_path=tmp_path)
    evidence = observation(state, "PASSED tests/test_a.py::test_a\nFAILED tests/test_a.py::test_c", generation=2, repo_path=tmp_path)
    delta = evidence["test_delta"]
    assert delta["fixed_tests"] == ["tests/test_a.py::test_a"]
    assert delta["newly_failed_tests"] == []
    assert delta["previously_observed_not_reported"] == []
    assert delta["still_failing_tests"] == ["tests/test_a.py::test_c"]


def test_changed_test_contents_or_nodes_cannot_be_compared(tmp_path):
    state = AgentState(evidence_reflection=True)
    test = tmp_path / "test_a.py"
    test.write_text("first")
    observation(state, "FAILED tests/test_a.py::test_a", repo_path=tmp_path)
    test.write_text("second")
    assert observation(state, "PASSED tests/test_a.py::test_a", code=0, repo_path=tmp_path)["test_delta"] is None
    assert observation(state, "PASSED tests/test_a.py::test_a\nPASSED tests/test_a.py::test_b", code=0, repo_path=tmp_path)["test_delta"] is None


def test_changed_pytest_configuration_cannot_be_compared(tmp_path):
    state = AgentState(evidence_reflection=True)
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    observation(state, "FAILED tests/test_a.py::test_a", repo_path=tmp_path)
    config.write_text("[pytest]\naddopts = -q\n")
    evidence = observation(state, "PASSED tests/test_a.py::test_a", code=0, repo_path=tmp_path)
    assert evidence["comparison_status"] == "not_comparable"
    assert evidence["test_delta"] is None


def test_primary_assertion_and_cleanup_exception_are_both_preserved():
    state = AgentState(evidence_reflection=True)
    result = observation(state, "AssertionError: expected value\nNameError: cleanup_name is not defined")
    assert "AssertionError: expected value" in result["diagnostic_output"]
    assert "NameError: cleanup_name" in result["diagnostic_output"]
    assert "exception" not in result


def test_evidence_model_payload_is_single_observation():
    state = AgentState(evidence_reflection=True)
    result = {"ok": False, "tool_name": "run_tests", "summary": "legacy summary", "data": {
        "command": "pytest -q", "exit_code": 1,
        "stdout": "AssertionError: target failed\nNameError: cleanup failed",
        "failure_summary": {"short_summary": "legacy summary", "exception": {"type": "NameError"}},
    }, "error": {"type": "test_failure"}}
    result["test_observation"] = record_test_evidence(state, result, scope="full", generation=1)
    payload = ToolExecutor.summarize_for_model(result, max_chars=10000)
    assert payload.count("TEST_OBSERVATION") == 1
    assert "AssertionError: target failed" in payload
    assert "NameError: cleanup failed" in payload
    assert "legacy summary" not in payload
    del result["test_observation"]
    assert "failure_summary" in ToolExecutor.summarize_for_model(result, max_chars=10000)


def test_scope_and_missing_outcomes_are_not_comparable():
    state = AgentState(evidence_reflection=True)
    observation(state, "FAILED tests/test_a.py::test_a")
    assert observation(state, "PASSED tests/test_a.py::test_a", code=0, scope="targeted")["test_delta"] is None
    assert observation(state, "1 passed", code=0)["test_delta"] is None
    assert not state.recovery_active


def test_recovery_route_keeps_candidate_and_diff_gates():
    state = AgentState(phase="verify", evidence_reflection=True, recovery_active=True,
                       has_reproduction_evidence=True, workspace_generation=1)
    state.remember_candidate("pkg/app.py", reason="read", evidence="read")
    names = {tool["name"] for tool in build_tools_for_state(state)}
    assert {"python_repl", "grep", "undo", "edit_file"} <= names
    assert "search_graph" not in names
    policy = ToolPolicy()
    assert policy.validate(state=state, tool_name="edit_file", tool_input={"relative_path": "pkg/app.py"}) is None
    assert policy.validate(state=state, tool_name="edit_file", tool_input={"relative_path": "pkg/other.py"}) is not None
    assert policy.validate(state=state, tool_name="run_tests", tool_input={}) is not None
    state.recovery_active = False
    assert policy.validate(state=state, tool_name="edit_file", tool_input={"relative_path": "pkg/app.py"}) is not None
