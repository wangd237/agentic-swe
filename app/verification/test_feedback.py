"""Observable test evidence; deliberately no repair-cause or action classification."""
from __future__ import annotations

import json
import re
import hashlib
from pathlib import Path
from typing import Any

from app.core.state import AgentState

# Only explicit node outcomes are compared. A missing node is never a pass.
_NODE = re.compile(r"^(?P<node>\S+::\S+)\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", re.M)
_FAILED = re.compile(r"^FAILED\s+(?P<node>\S+::\S+)", re.M)
_STARTUP = re.compile(r"Plugin already registered under a different name|ERROR collecting|errors? during collection|INTERNALERROR>|UsageError:|pytest: error:|unrecognized arguments|file or directory not found", re.I)
_PYTEST_FINISHED = re.compile(r"(?:^|\n)=*\s*(?:\d+\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed)(?:,\s*)?)+\s+in\s+[\d.]+s", re.I)


def _test_inputs_fingerprint(repo_path: str | None) -> str | None:
    """Conservative snapshot of test and test configuration contents."""
    root = Path(repo_path) if repo_path else None
    if root is None or not root.is_dir():
        return None
    digest = hashlib.sha256()
    names = {"pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", "conftest.py"}
    try:
        paths = sorted(p for p in root.rglob("*") if p.is_file() and
                       not any(part.startswith(".") or part in {"node_modules", "__pycache__", "venv"} for part in p.relative_to(root).parts) and
                       (p.name in names or p.suffix == ".py" and ("tests" in p.parts or p.name.startswith("test_"))))
        for path in paths:
            digest.update(str(path.relative_to(root)).encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    except OSError:
        return None
    return digest.hexdigest()


def record_test_evidence(state: AgentState, result: dict[str, Any], *,
                         scope: str, generation: int) -> dict[str, Any]:
    data = result.get("data") or {}
    error = result.get("error") or {}
    stdout, stderr = data.get("stdout") or "", data.get("stderr") or ""
    def as_text(value: Any) -> str:
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    output = as_text(stdout) + "\n" + as_text(stderr)
    exit_code = data.get("exit_code")
    timed_out = error.get("type") == "timeout"
    startup = _STARTUP.search(output)
    blocked = bool(data.get("policy_blocked"))
    nodes = {m["node"]: m["status"].lower() for m in _NODE.finditer(output)}
    nodes.update({m["node"]: "failed" for m in _FAILED.finditer(output)})
    nodes.update({m["node"]: "passed" for m in re.finditer(r"^PASSED\s+(?P<node>\S+::\S+)", output, re.M)})
    nodes.update({m["node"]: "error" for m in re.finditer(r"^ERROR\s+(?P<node>\S+::\S+)", output, re.M)})
    command = data.get("command") or data.get("original_command")
    finished = bool(_PYTEST_FINISHED.search(output)) if command and "pytest" in command else False
    if startup or timed_out or blocked or exit_code is None or not finished:
        comparable = False
    else:
        comparable = bool(nodes)
    fingerprint = _test_inputs_fingerprint(data.get("repo_path")) if scope != "probe" or comparable else None
    key = json.dumps([scope, command], ensure_ascii=False)
    previous = state.test_observations.get(key) if command else None
    delta = None
    if comparable and previous and previous["comparable"] and fingerprint is not None and previous.get("fingerprint") == fingerprint and before_keys_equal(previous["nodes"], nodes):
        before = previous["nodes"]
        common = before.keys() & nodes.keys()
        bad = {"failed", "error"}
        delta = {
            "fixed_tests": sorted(n for n in common if before[n] in bad and nodes[n] == "passed"),
            "still_failing_tests": sorted(n for n in common if before[n] in bad and nodes[n] in bad),
            "newly_failed_tests": sorted(n for n in common if before[n] == "passed" and nodes[n] in bad),
            "previously_observed_not_reported": sorted(before.keys() - nodes.keys()),
            "comparison_basis": "same command, scope, test/config contents and observed nodes; completed execution",
            "previous_generation": previous["generation"],
        }
    if command and not blocked:
        state.test_observations[key] = {"nodes": nodes, "comparable": comparable, "generation": generation, "fingerprint": fingerprint}
    reason = None if delta is not None else ("no previous comparable observation or test conditions changed")
    evidence = {
        "command": command, "scope": scope, "workspace_generation": generation,
        **({"probe_id": data.get("probe_id"), "assertion_failed": data.get("assertion_failed", False)} if scope == "probe" else {}),
        "exit_code": exit_code, "timed_out": timed_out,
        "tool_error_type": error.get("type"), "policy_blocked": blocked,
        "startup_or_collection_signal": startup.group(0) if startup else None,
        "observed_node_outcomes": nodes, "test_delta": delta, "comparison_status": "comparable" if delta is not None else "not_comparable", "comparison_reason": reason,
        "collection_completed": False if startup else (True if finished else None),
        "observed_node_count": len(nodes),
        "diagnostic_output": ((output if len(output) <= 12000 else output[:6000] + "\n...<middle omitted; see raw stdout/stderr>...\n" + output[-6000:]) if output.strip() else error.get("message", "")),
        "diagnostic_truncated": len(output) > 12000,
        "log_index": {"stdout_chars": len(as_text(stdout)), "stderr_chars": len(as_text(stderr))},
        "duration_sec": data.get("duration_sec"),
    }
    if not blocked and scope != "probe":
        state.recovery_active = generation > 0 and not result.get("ok", False)
    return evidence


def probe_verdict(result: dict[str, Any], evidence: dict[str, Any]) -> str:
    """Process completion alone is not evidence of successful verification."""
    if evidence.get("startup_or_collection_signal") or evidence.get("timed_out") or evidence.get("policy_blocked") or evidence.get("exit_code") is None:
        return "blocked"
    outcomes = evidence.get("observed_node_outcomes", {}).values()
    output = evidence.get("diagnostic_output", "")
    if evidence.get("assertion_failed") or "failed" in outcomes or re.search(r"\b[1-9]\d*\s+failed\b", output, re.I):
        return "failed"
    if "error" in outcomes or re.search(r"\b[1-9]\d*\s+errors?\b", output, re.I):
        return "blocked"
    if result.get("ok") and _PYTEST_FINISHED.search(output) and re.search(r"\b[1-9]\d*\s+passed\b", output):
        return "passed"
    return "unknown"


def before_keys_equal(before: dict[str, str], after: dict[str, str]) -> bool:
    return before.keys() == after.keys()


def is_non_product_signal(evidence: dict[str, Any]) -> bool:
    """Suppress automatic localization from unreliable execution evidence."""
    return bool(evidence["startup_or_collection_signal"] or evidence["timed_out"]
                or evidence["policy_blocked"] or evidence["exit_code"] is None)


def evidence_message(evidence: dict[str, Any], changed_files: list[str] | None = None) -> str:
    # Bound the model-visible payload while retaining complete observations in trace.
    view = {**evidence, "changed_files": changed_files}
    nodes = evidence["observed_node_outcomes"]
    view["observed_node_outcomes"] = dict(list(nodes.items())[:40])
    view["node_outcomes_truncated"] = len(nodes) > 40
    if evidence["test_delta"] is not None:
        view["test_delta"] = {
            key: {"count": len(value), "sample": value[:40]} if isinstance(value, list) else value
            for key, value in evidence["test_delta"].items()
        }
    return (
        "TEST_OBSERVATION (observations, not a diagnosis):\n"
        + json.dumps(view, ensure_ascii=False)
        + "\nInfer whether this is a product failure, environment issue, expected experiment "
          "or unknown. Missing outcomes are unknown. Decide whether to inspect, experiment, "
          "continue patching, undo or verify; no cause or action is prescribed. "
          "Do not treat startup errors or a changed failure signature as proof of patch failure or progress."
    )
