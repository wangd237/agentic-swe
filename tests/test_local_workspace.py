"""Tests for LocalWorkspace safety, undo conflict protection, and command change tracking."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.tools.builtin.show_diff import show_diff
from app.workspace import EditConflictError, LocalWorkspace


def _init_user_git_repo(repo: Path) -> str:
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Real User"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "user@example.com"], cwd=repo, check=True, capture_output=True)
    (repo / "dirty.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "target.py").write_bytes(b"line1\r\nline2\r\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "user initial"], cwd=repo, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    # User has pre-existing uncommitted changes and untracked files
    (repo / "dirty.py").write_text("x = 999  # user uncommitted work\n", encoding="utf-8")
    (repo / "untracked_notes.txt").write_text("do not touch\n", encoding="utf-8")
    return head


def test_local_workspace_preserves_git_history_and_user_dirty_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    initial_head = _init_user_git_repo(repo)

    ws = LocalWorkspace(repo)
    try:
        # Agent edits target.py (preserving CRLF) and creates new_file.py
        pre1 = ws.begin_agent_edit("target.py")
        (repo / "target.py").write_bytes(b"line1\r\nline2_fixed\r\n")
        rec1 = ws.finish_agent_edit(pre1, tool_name="edit_file")
        assert rec1 is not None

        pre2 = ws.begin_agent_edit("new_file.py")
        (repo / "new_file.py").write_text("hello = 'world'\n", encoding="utf-8")
        rec2 = ws.finish_agent_edit(pre2, tool_name="write_file")
        assert rec2 is not None

        # Git history must be completely untouched
        current_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        assert current_head == initial_head
        tags = subprocess.check_output(["git", "tag"], cwd=repo, text=True).strip()
        assert tags == ""

        # show_diff with LocalWorkspace only includes Agent's changes, not user's dirty.py
        diff_res = show_diff(str(repo), workspace=ws)
        assert diff_res["ok"] is True
        assert diff_res["data"]["changed_files"] == ["new_file.py", "target.py"]
        assert "dirty.py" not in diff_res["data"]["diff_text"]
        assert "line2_fixed" in diff_res["data"]["diff_text"]

        # Undo removes Agent-created file and restores target.py with exact original CRLF bytes
        undone2 = ws.undo_last_edit()
        assert undone2.relative_path == "new_file.py"
        assert not (repo / "new_file.py").exists()

        undone1 = ws.undo_last_edit()
        assert undone1.relative_path == "target.py"
        assert (repo / "target.py").read_bytes() == b"line1\r\nline2\r\n"
        assert ws.agent_changed_files() == []

        # User's pre-existing uncommitted changes and untracked files remain intact
        assert (repo / "dirty.py").read_text(encoding="utf-8") == "x = 999  # user uncommitted work\n"
        assert (repo / "untracked_notes.txt").read_text(encoding="utf-8") == "do not touch\n"
    finally:
        ws.close()


def test_undo_refuses_when_user_modifies_file_after_agent_edit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "app.py"
    target.write_text("v = 1\n", encoding="utf-8")

    ws = LocalWorkspace(repo)
    try:
        pre = ws.begin_agent_edit("app.py")
        target.write_text("v = 2\n", encoding="utf-8")
        ws.finish_agent_edit(pre, tool_name="edit_file")

        # User subsequently edits the same file
        target.write_text("v = 3  # user follow-up\n", encoding="utf-8")

        with pytest.raises(EditConflictError):
            ws.undo_last_edit()

        # User's subsequent edit must remain untouched
        assert target.read_text(encoding="utf-8") == "v = 3  # user follow-up\n"
        assert ws.undo_depth == 1
    finally:
        ws.close()


def test_local_workspace_blocks_git_internals_and_path_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    ws = LocalWorkspace(repo)
    try:
        with pytest.raises(ValueError):
            ws.begin_agent_edit(".git/config")
        with pytest.raises(ValueError):
            ws.begin_agent_edit("../outside.py")
    finally:
        ws.close()
