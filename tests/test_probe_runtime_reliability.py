from __future__ import annotations

import sys
from pathlib import Path

from app.agent.convergence import AutonomousConvergenceMonitor
from app.tools.builtin.run_probe import resolve_target_python, run_probe
from app.verification.test_feedback import probe_verdict


def test_probe_interpreter_and_isolation(tmp_path: Path):
    source = tmp_path / "value.txt"
    source.write_text("before", encoding="utf-8")
    assert resolve_target_python(tmp_path, f'"{sys.executable}" -m pytest') == str(Path(sys.executable).absolute())
    result = run_probe(str(tmp_path), code="from pathlib import Path\nPath('value.txt').write_text('after')\n", test_command=f'"{sys.executable}" -m pytest')
    assert result["ok"]
    assert result["data"]["python_executable"] == str(Path(sys.executable).absolute())
    assert result["data"]["copy_duration_sec"] >= 0
    assert source.read_text(encoding="utf-8") == "before"
    source.write_text("new", encoding="utf-8")
    result = run_probe(str(tmp_path), code="from pathlib import Path\nassert Path('value.txt').read_text() == 'new'\n")
    assert result["ok"]


def test_probe_verdict_not_process_status():
    ok = {"ok": True}
    base = {"exit_code": 0}
    assert probe_verdict(ok, base) == "unknown"
    assert probe_verdict(ok, {**base, "startup_or_collection_signal": "INTERNALERROR>"}) == "blocked"
    assert probe_verdict(ok, {**base, "diagnostic_output": "1 failed in 0.1s"}) == "failed"
    assert probe_verdict(ok, {**base, "diagnostic_output": "2 passed in 0.1s"}) == "passed"
    assert probe_verdict(ok, {**base, "diagnostic_output": "1 error in 0.1s"}) == "blocked"


def test_blocked_probe_and_wall_clock_guard():
    monitor = AutonomousConvergenceMonitor(max_iterations=32, wall_clock_budget_sec=1800)
    for idx in range(3):
        state, checkpoints = monitor.observe_turn(
            iteration_index=idx, workspace_generation=1, has_reproduction_evidence=True,
            modified_files=["a.py"], last_full_verified_generation=1,
            last_full_verified_exit_code=0, unresolved_probes_count=0,
            turn_had_write=False, turn_probe_outcomes=["blocked"], elapsed_sec=1640 if idx == 2 else 100,
        )
    assert monitor.probes_passed == 0
    assert monitor.env_blocked_probes == 3
    assert "time_remaining=160s" in state
    assert {event["kind"] for event in checkpoints} == {"post_patch_checkpoint", "verified_state_guard"}
