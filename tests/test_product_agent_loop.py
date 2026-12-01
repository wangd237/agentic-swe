"""Tests for the unified product AgentLoop, Session resume, tightened permissions, and eval_adapter."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from app.agent.loop import AgentLoop
from app.core.config import AgentConfig
from app.eval_adapter import run_benchmark_task
from app.session import Session
from app.tools.permissions import PermissionDecision, PermissionPolicy


class FakeChatClient:
    """Deterministic scripted LLM client for testing AgentLoop end-to-end."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create_message(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.calls.append(
            {"system_prompt": system_prompt, "message_count": len(messages), "tool_count": len(tools)}
        )
        if not self._responses:
            return {"content": [{"type": "text", "text": "Done."}], "usage": {"total_tokens": 50, "prompt_tokens": 40}}
        return self._responses.pop(0)


def test_agent_loop_pure_qa_requires_no_edits_or_tests(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    client = FakeChatClient(
        [
            {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"relative_path": "calc.py"}}
                ],
                "usage": {"total_tokens": 100, "prompt_tokens": 80},
            },
            {
                "content": [{"type": "text", "text": "`add(a, b)` returns the sum of `a` and `b`."}],
                "usage": {"total_tokens": 120, "prompt_tokens": 100},
            },
        ]
    )
    session = Session(repo, config=AgentConfig(approval_mode="ask"), session_dir=tmp_path / "sess")
    try:
        loop = AgentLoop(session, client=client)
        res = loop.run_turn("Explain what calc.py does.")
        assert res.stopped_reason == "completed"
        assert res.turns_used == 2
        assert res.changed_files == []
        assert "sum" in res.final_text
        assert res.total_tokens == 220
        assert (tmp_path / "sess" / "metrics.jsonl").is_file()
        assert (tmp_path / "sess" / "messages.jsonl").is_file()
    finally:
        session.close()


def test_agent_loop_multi_turn_edit_verify_undo_and_resume(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "user_dirty.txt").write_text("keep me\n", encoding="utf-8")

    py = sys.executable
    client = FakeChatClient(
        [
            # Turn 1: edit -> run_command -> show_diff -> finish
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "calc.py",
                            "old_string": "return a - b",
                            "new_string": "return a + b",
                        },
                    }
                ],
                "usage": {"total_tokens": 150, "prompt_tokens": 120},
            },
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "c1",
                        "name": "run_command",
                        "input": {"command": f'"{py}" -c "import calc; assert calc.add(2, 3) == 5"'},
                    }
                ],
                "usage": {"total_tokens": 160, "prompt_tokens": 130},
            },
            {
                "content": [{"type": "tool_use", "id": "d1", "name": "show_diff", "input": {}}],
                "usage": {"total_tokens": 170, "prompt_tokens": 140},
            },
            {
                "content": [{"type": "text", "text": "Fixed `add` to return `a + b` and verified."}],
                "usage": {"total_tokens": 180, "prompt_tokens": 150},
            },
            # Turn 2: make another edit then undo it
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e2",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "calc.py",
                            "old_string": "return a + b",
                            "new_string": "return a * b",
                        },
                    }
                ],
                "usage": {"total_tokens": 190, "prompt_tokens": 160},
            },
            {
                "content": [{"type": "tool_use", "id": "u1", "name": "undo_last_edit", "input": {}}],
                "usage": {"total_tokens": 200, "prompt_tokens": 170},
            },
            {
                "content": [{"type": "text", "text": "Reverted the accidental multiply change."}],
                "usage": {"total_tokens": 210, "prompt_tokens": 180},
            },
        ]
    )

    sess_dir = tmp_path / "sess"
    session = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=sess_dir)
    try:
        loop = AgentLoop(session, client=client)
        r1 = loop.run_turn("Fix add() in calc.py")
        assert r1.stopped_reason == "completed"
        assert r1.changed_files == ["calc.py"]
        assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")

        r2 = loop.run_turn("Try multiply then undo it")
        assert r2.stopped_reason == "completed"
        assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")
        assert (repo / "user_dirty.txt").read_text(encoding="utf-8") == "keep me\n"
        msg_count_before = len(session.messages)
    finally:
        session.close()

    # Resume session and verify persisted message history & counters
    resumed = Session.resume(sess_dir, config=AgentConfig(approval_mode="auto"))
    try:
        assert len(resumed.messages) == msg_count_before
        assert resumed.total_llm_calls == 7
        assert resumed.total_tokens == 1260
    finally:
        resumed.close()


def test_tightened_permissions_read_only_and_session_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    policy = PermissionPolicy(workspace_root=repo, approval_mode="ask")

    # cat / ls / git log --output are NOT auto-allowed
    assert policy.evaluate("run_command", {"command": "cat /etc/passwd"}).decision is PermissionDecision.ASK
    assert policy.evaluate("run_command", {"command": "git log --output=out.txt"}).decision is PermissionDecision.ASK
    assert policy.evaluate("run_command", {"command": "git status"}).decision is PermissionDecision.ALLOW

    # Arbitrary python -c and compound shell commands cannot get broad session grants
    ev_py = policy.evaluate("run_command", {"command": 'python -c "print(1)"'})
    assert ev_py.decision is PermissionDecision.ASK
    assert ev_py.scope_key is None

    ev_pipe = policy.evaluate("run_command", {"command": "pytest -q && echo done"})
    assert ev_pipe.decision is PermissionDecision.ASK
    assert ev_pipe.scope_key is None

    # Well-scoped pytest / python -m pytest CAN get session grants
    assert policy.evaluate("run_command", {"command": "pytest -q"}).scope_key == "cmd:pytest"
    assert policy.evaluate("run_command", {"command": "python -m pytest -q"}).scope_key == "cmd:python -m pytest"


def test_eval_adapter_runs_unified_product_loop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    repo_root = tmp_path / "root"
    src_repo = repo_root / "sample_repo"
    src_repo.mkdir(parents=True)
    (src_repo / "mod.py").write_text("def greet():\n    return 'bye'\n", encoding="utf-8")

    task_path = repo_root / "task.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "unit_eval_01",
                "repo_name": "sample_repo",
                "repo_path": "sample_repo",
                "issue_title": "greet returns wrong word",
                "issue_text": "greet() should return 'hello'.",
                "test_command": f'"{sys.executable}" -c "import mod; assert mod.greet() == \'hello\'"',
                "success_criteria": "greet() returns 'hello'",
                "difficulty": "easy",
                "tags": ["bugfix"],
            }
        ),
        encoding="utf-8",
    )

    client = FakeChatClient(
        [
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "mod.py",
                            "old_string": "return 'bye'",
                            "new_string": "return 'hello'",
                        },
                    }
                ],
                "usage": {"total_tokens": 90, "prompt_tokens": 70},
            },
            {
                "content": [{"type": "text", "text": "Updated greet() to return 'hello'."}],
                "usage": {"total_tokens": 95, "prompt_tokens": 75},
            },
        ]
    )

    out = run_benchmark_task(task_path=task_path, repo_root=repo_root, client=client)
    res = out["result"]
    assert res["final_status"] == "success"
    assert res["patch_applied"] is True
    assert res["changed_files"] == ["mod.py"]
    assert res["tool_stats"]["llm_usage"]["call_count"] == 2
    assert (Path(out["run_dir"]) / "result.json").is_file()
    assert (Path(out["run_dir"]) / "trace.json").is_file()
