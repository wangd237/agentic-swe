"""Targeted tests for the 6 Phase 2/3 engineering review fixes."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from app.agent.loop import AgentLoop
from app.core.config import AgentConfig
from app.eval_adapter import run_benchmark_task
from app.runtime.message_journal import MessageJournal
from app.session import Session
from app.tools.builtin.run_command import run_command
from app.tools.runtime import ProductToolRuntime


class ScriptedClient:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)

    def create_message(self, *, system_prompt, messages, tools) -> dict[str, Any]:
        if not self._responses:
            return {"content": [{"type": "text", "text": "done"}], "usage": {"total_tokens": 20, "prompt_tokens": 15}}
        return self._responses.pop(0)


def test_fix1_probe_verdict_counting_and_generation_consistency(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

    # 1. Failing probe must increment probes_failed, NOT probes_passed
    client = ScriptedClient(
        [
            {
                "content": [
                    {"type": "tool_use", "id": "p1", "name": "run_probe", "input": {"code": "assert False, 'boom'"}}
                ],
                "usage": {"total_tokens": 50, "prompt_tokens": 40},
            },
            {
                "content": [{"type": "text", "text": "Observed probe failure."}],
                "usage": {"total_tokens": 60, "prompt_tokens": 50},
            },
        ]
    )
    session = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=tmp_path / "s1")
    try:
        loop = AgentLoop(session, client=client)
        res = loop.run_turn("run a failing probe")
        assert res.convergence_metrics["probes_failed"] == 1
        assert res.convergence_metrics["probes_passed"] == 0
    finally:
        session.close()

    # 2. run_command modifying a file records evidence at pre-command generation
    session2 = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=tmp_path / "s2")
    try:
        runtime = ProductToolRuntime(session2)
        gen_before = session2.workspace.generation
        res_cmd = runtime.execute(
            "run_command",
            {
                "command": (
                    f'"{sys.executable}" -c "open(\'side_effect.txt\', \'w\').write(\'1\'); '
                    'print(\'1 passed in 0.01s\')" # pytest'
                )
            },
        )
        assert res_cmd["ok"] is True
        assert session2.workspace.generation == gen_before + 1
        assert res_cmd["evidence"]["workspace_generation"] == gen_before
    finally:
        session2.close()


def test_fix2_tool_schema_validation_and_exception_isolation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    session = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=tmp_path / "s")
    try:
        rt = ProductToolRuntime(session)
        r1 = rt.execute("read_file", {})
        assert r1["ok"] is False and r1["error"]["type"] == "schema_validation_error"

        r2 = rt.execute("list_files", {"unexpected_param": 123})
        assert r2["ok"] is False and r2["error"]["type"] == "schema_validation_error"

        r3 = rt.execute("grep", {"pattern": 999})
        assert r3["ok"] is False and r3["error"]["type"] == "schema_validation_error"

        # Simulated unexpected runtime crash inside handler is caught cleanly
        def boom(*_args, **_kwargs):
            raise RuntimeError("boom inside handler")

        rt._execute_validated = boom  # type: ignore[method-assign]
        r4 = rt.execute("show_diff", {})
        assert r4["ok"] is False and r4["error"]["type"] == "tool_execution_error"
    finally:
        session.close()


def test_fix3_search_cache_invalidation_on_command_and_new_turn(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "data.py").write_text("ALPHA = 1\n", encoding="utf-8")

    session = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=tmp_path / "s")
    try:
        rt = ProductToolRuntime(session)
        first = rt.execute("grep", {"pattern": "BETA"})
        assert first["ok"] is True and first["data"]["match_count"] == 0

        # Same query cached on unchanged generation
        dup = rt.execute("grep", {"pattern": "BETA"})
        assert dup["data"].get("duplicate_search") is True

        # Terminal command modifies data.py -> cache must invalidate
        rt.execute(
            "run_command",
            {"command": f'"{sys.executable}" -c "open(\'data.py\', \'w\').write(\'BETA = 2\\n\')"'},
        )
        after_cmd = rt.execute("grep", {"pattern": "BETA"})
        assert not after_cmd["data"].get("duplicate_search")
        assert after_cmd["data"]["match_count"] == 1

        # External user edit between turns -> invalidated at start of new AgentLoop.run_turn
        (repo / "data.py").write_text("GAMMA = 3\n", encoding="utf-8")
        loop = AgentLoop(session, client=ScriptedClient([]), tool_runtime=rt)
        loop.run_turn("new turn")
        after_turn = rt.execute("grep", {"pattern": "BETA"})
        assert not after_turn["data"].get("duplicate_search")
        assert after_turn["data"]["match_count"] == 0
    finally:
        session.close()


def test_fix4_session_resume_persists_workspace_and_preserves_backups(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    sess_dir = tmp_path / "sess"

    s1 = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=sess_dir)
    try:
        rt1 = ProductToolRuntime(s1)
        assert rt1.execute("edit_file", {"relative_path": "a.py", "old_string": "a = 1", "new_string": "a = 2"})["ok"]
        assert (sess_dir / "workspace_state.json").is_file()
        assert (sess_dir / "backups" / "snap_000001.bin").is_file()
    finally:
        s1.close()

    # Resume session: must restore undo stack and NOT overwrite snap_000001.bin
    s2 = Session.resume(sess_dir, config=AgentConfig(approval_mode="auto"))
    try:
        assert s2.workspace.undo_depth == 1
        assert s2.workspace.agent_changed_files() == ["a.py"]

        rt2 = ProductToolRuntime(s2)
        assert rt2.execute("edit_file", {"relative_path": "b.py", "old_string": "b = 1", "new_string": "b = 2"})["ok"]
        assert (sess_dir / "backups" / "snap_000002.bin").is_file()
        assert (sess_dir / "backups" / "snap_000001.bin").read_text(encoding="utf-8") == "a = 1\n"

        # Undo b.py then a.py across resumed session boundary
        assert rt2.execute("undo_last_edit", {})["ok"]
        assert (repo / "b.py").read_text(encoding="utf-8") == "b = 1\n"
        assert rt2.execute("undo_last_edit", {})["ok"]
        assert (repo / "a.py").read_text(encoding="utf-8") == "a = 1\n"
        assert s2.workspace.undo_depth == 0
    finally:
        s2.close()


def test_fix5_cancellation_terminates_subprocess_and_keeps_message_pairing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "x.py").write_text("x = 1\n", encoding="utf-8")

    # 1. Subprocess cancellation terminates quickly
    cancel_flag = False

    def trigger_cancel():
        nonlocal cancel_flag
        time.sleep(0.25)
        cancel_flag = True

    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()
    started = time.perf_counter()
    res = run_command(
        repo,
        command=f'"{sys.executable}" -c "import time; time.sleep(30)"',
        timeout_sec=20,
        cancel_check=lambda: cancel_flag,
    )
    elapsed = time.perf_counter() - started
    t.join()
    assert res["ok"] is False
    assert res["data"]["cancelled"] is True
    assert res["error"]["type"] == "cancelled"
    assert elapsed < 5.0

    # 2. Mid-batch tool cancellation preserves 1:1 tool_use <-> tool_result pairing in MessageJournal
    calls = 0

    def cancel_after_first() -> bool:
        return calls >= 1

    sess_dir = tmp_path / "sess_cancel"
    session = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=sess_dir)
    try:
        rt = ProductToolRuntime(session)
        orig_exec = rt.execute

        def counting_exec(name, inp, *, cancel_check=None):
            nonlocal calls
            r = orig_exec(name, inp, cancel_check=cancel_check)
            calls += 1
            return r

        rt.execute = counting_exec  # type: ignore[method-assign]
        client = ScriptedClient(
            [
                {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "e1",
                            "name": "edit_file",
                            "input": {"relative_path": "x.py", "old_string": "x = 1", "new_string": "x = 2"},
                        },
                        {
                            "type": "tool_use",
                            "id": "e2",
                            "name": "edit_file",
                            "input": {"relative_path": "x.py", "old_string": "x = 2", "new_string": "x = 3"},
                        },
                    ],
                    "usage": {"total_tokens": 50, "prompt_tokens": 40},
                }
            ]
        )
        loop = AgentLoop(session, client=client, tool_runtime=rt)
        turn = loop.run_turn("do two edits", cancel_check=cancel_after_first)
        assert turn.stopped_reason == "cancelled"
        assert (repo / "x.py").read_text(encoding="utf-8") == "x = 2\n"

        replayed = MessageJournal.replay(sess_dir / "messages.jsonl")
        asst = replayed[-2]
        usr = replayed[-1]
        tool_use_ids = [b["id"] for b in asst["content"] if b["type"] == "tool_use"]
        tool_result_ids = [b["tool_use_id"] for b in usr["content"] if b["type"] == "tool_result"]
        assert tool_use_ids == ["e1", "e2"]
        assert tool_result_ids == ["e1", "e2"]
    finally:
        session.close()


def test_fix6_eval_adapter_verifies_configured_test_and_stages_new_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    repo_root = tmp_path / "root"
    src_repo = repo_root / "sample_repo"
    src_repo.mkdir(parents=True)
    (src_repo / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")

    task_path = repo_root / "task.json"
    task_path.write_text(
        json.dumps(
            {
                "task_id": "unit_eval_fix6",
                "repo_name": "sample_repo",
                "repo_path": "sample_repo",
                "issue_title": "val should return 2",
                "issue_text": "Return 2 from val().",
                "test_command": f'"{sys.executable}" -c "import mod; assert mod.val() == 2"',
                "success_criteria": "val() == 2",
                "difficulty": "easy",
                "tags": ["bugfix"],
            }
        ),
        encoding="utf-8",
    )

    # Wrong fix -> eval_adapter must report failed (configured_test_passed=False)
    bad_client = ScriptedClient(
        [
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "edit_file",
                        "input": {"relative_path": "mod.py", "old_string": "return 1", "new_string": "return 999"},
                    }
                ],
                "usage": {"total_tokens": 50, "prompt_tokens": 40},
            },
            {"content": [{"type": "text", "text": "Done."}], "usage": {"total_tokens": 60, "prompt_tokens": 50}},
        ]
    )
    bad_out = run_benchmark_task(task_path=task_path, repo_root=repo_root, client=bad_client)
    assert bad_out["result"]["final_status"] == "failed"
    assert bad_out["result"]["agent_execution_status"] == "completed"
    assert bad_out["result"]["verification_status"] == "failed"
    assert bad_out["result"]["configured_test_passed"] is False
    assert (Path(bad_out["run_dir"]) / "task.json").is_file()

    # Env-blocked configured test (e.g. plugin startup conflict) -> verification_status='env_blocked'
    env_blocked_task = repo_root / "task_env_blocked.json"
    env_blocked_task.write_text(
        json.dumps(
            {
                "task_id": "unit_eval_env_blocked",
                "repo_name": "sample_repo",
                "repo_path": "sample_repo",
                "issue_title": "val should return 2",
                "issue_text": "Return 2 from val().",
                "test_command": f'"{sys.executable}" -c "import sys; print(\'Plugin already registered under a different name\'); sys.exit(4)"',
                "success_criteria": "val() == 2",
                "difficulty": "easy",
                "tags": ["bugfix"],
            }
        ),
        encoding="utf-8",
    )
    env_client = ScriptedClient(
        [
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "edit_file",
                        "input": {"relative_path": "mod.py", "old_string": "return 1", "new_string": "return 2"},
                    }
                ],
                "usage": {"total_tokens": 50, "prompt_tokens": 40},
            },
            {"content": [{"type": "text", "text": "Done."}], "usage": {"total_tokens": 60, "prompt_tokens": 50}},
        ]
    )
    env_out = run_benchmark_task(task_path=env_blocked_task, repo_root=repo_root, client=env_client)
    assert env_out["result"]["agent_execution_status"] == "completed"
    assert env_out["result"]["verification_status"] == "env_blocked"
    assert env_out["result"]["final_status"] == "failed"

    # Working fix + newly created file -> success and git diff initial includes new file
    good_client = ScriptedClient(
        [
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "edit_file",
                        "input": {"relative_path": "mod.py", "old_string": "return 1", "new_string": "return 2"},
                    },
                    {
                        "type": "tool_use",
                        "id": "w1",
                        "name": "write_file",
                        "input": {"relative_path": "helper.py", "content": "X = 2\n"},
                    },
                ],
                "usage": {"total_tokens": 50, "prompt_tokens": 40},
            },
            {"content": [{"type": "text", "text": "Fixed."}], "usage": {"total_tokens": 60, "prompt_tokens": 50}},
        ]
    )
    good_out = run_benchmark_task(task_path=task_path, repo_root=repo_root, client=good_client)
    assert good_out["result"]["final_status"] == "success"
    assert good_out["result"]["configured_test_passed"] is True
    # Regression guard: run_dir must live under <repo_root>/logs/trajectories/<task_id>/<run_id>
    # so read-only container roots (where only /run/logs is writable) never fail with EROFS.
    expected_parent = repo_root / "logs" / "trajectories" / "unit_eval_fix6"
    assert Path(good_out["run_dir"]).parent == expected_parent
    assert not (repo_root / "unit_eval_fix6").exists()
    diff = subprocess.check_output(
        ["git", "-C", str(Path(good_out["run_dir"]) / "workspace"), "diff", "initial", "--"],
        text=True,
    )
    assert "helper.py" in diff
    assert "return 2" in diff


def test_temp_dirs_ignored_in_workspace_changes_and_probe_exclude_dirs(tmp_path: Path) -> None:
    from app.tools.builtin.run_probe import run_probe
    from app.workspace import LocalWorkspace

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "heavy_corpus").mkdir()
    (repo / "heavy_corpus" / "giant.txt").write_text("big\n", encoding="utf-8")

    # 1. .pytest_tmp files created by terminal commands must not pollute command_modified_files
    ws = LocalWorkspace(repo)
    try:
        res = run_command(
            repo,
            command=(
                f'"{sys.executable}" -c "import pathlib; '
                'p = pathlib.Path(\'.pytest_tmp/sub\'); p.mkdir(parents=True, exist_ok=True); '
                '(p / \'tmp.txt\').write_text(\'noise\')"'
            ),
            workspace=ws,
        )
        assert res["ok"] is True
        assert ws.command_modified_files == []
        assert res["data"]["command_changes"] is None
    finally:
        ws.close()

    # 2. run_probe exclude_dirs skips copying excluded directory
    probe_res = run_probe(
        str(repo),
        code=(
            "import pathlib\n"
            "assert pathlib.Path('app.py').is_file()\n"
            "assert not pathlib.Path('heavy_corpus').exists()\n"
        ),
        exclude_dirs=("heavy_corpus",),
    )
    assert probe_res["ok"] is True

