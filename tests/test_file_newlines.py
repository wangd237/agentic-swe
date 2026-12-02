"""Regression tests for Windows snapshots edited inside Linux containers."""

import subprocess

import pytest

from app.runtime.git_workspace import initialize_git_workspace, commit_workspace_path
from app.tools.builtin.edit_file import edit_file
from app.tools.builtin.read_file import read_file
from app.tools.builtin.show_diff import show_diff
from app.tools.builtin.write_file import write_file


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("tool_ending", ["\n", "\r\n"])
def test_multiline_edit_preserves_physical_endings(tmp_path, ending, tool_ending):
    path = tmp_path / "app.py"
    path.write_bytes(ending.join([b"head = 0", b"def value():", b"    return 1", b"tail = 3"]))
    old = tool_ending.join(["def value():", "    return 1"])
    new = tool_ending.join(["def value():", "    result = 2", "    return result"])
    result = edit_file(str(tmp_path), path.name, old, new)
    assert result["ok"], result
    assert result["data"]["line_number"] == 2
    assert path.read_bytes() == ending.join(
        [b"head = 0", b"def value():", b"    result = 2", b"    return result", b"tail = 3"]
    )


def test_mixed_edit_preserves_untouched_bytes(tmp_path):
    path = tmp_path / "app.py"
    path.write_bytes(b"a = 1\r\nb = 2\nc = 3\r\nd = 4")
    assert edit_file(str(tmp_path), path.name, "b = 2\nc = 3", "b = 5\nc = 6")["ok"]
    assert path.read_bytes() == b"a = 1\r\nb = 5\nc = 6\r\nd = 4"


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
def test_write_existing_preserves_style_and_literal_escapes(tmp_path, ending):
    path = tmp_path / "app.py"
    path.write_bytes(b"x = 1" + ending)
    content = 'x = 2\ns = "\\r\\n"\n'
    result = write_file(str(tmp_path), path.name, content)
    assert result["ok"], result
    assert path.read_bytes() == ending.join([b"x = 2", b's = "\\r\\n"', b""])
    compile(path.read_bytes(), path.name, "exec")


def test_new_file_preserves_explicit_newlines(tmp_path):
    path = tmp_path / "app.py"
    assert write_file(str(tmp_path), path.name, "a = 1\r\nb = 2\r\n")["ok"]
    assert path.read_bytes() == b"a = 1\r\nb = 2\r\n"


def test_mixed_write_preserves_unchanged_line_endings(tmp_path):
    path = tmp_path / "app.py"
    path.write_bytes(b"a = 1\r\nb = 2\nc = 3\r\n")
    assert write_file(str(tmp_path), path.name, "a = 1\nb = 2\nc = 4\n")["ok"]
    assert path.read_bytes() == b"a = 1\r\nb = 2\nc = 4\r\n"


def test_read_edit_diff_and_patch_round_trip(tmp_path, monkeypatch):
    # Isolate Git configuration so the test exercises physical CRLF blobs.
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty-git-config"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    repo = tmp_path / "repo"
    repo.mkdir()
    path = repo / "app.py"
    before = b"a = 1\r\nb = 2\r\nc = 3\r\n"
    path.write_bytes(before)
    initialize_git_workspace(repo)
    observed = read_file(str(repo), path.name)
    assert observed["data"]["content"] == "a = 1\nb = 2\nc = 3\n"
    assert edit_file(str(repo), path.name, "b = 2", "b = 9")["ok"]
    after = b"a = 1\r\nb = 9\r\nc = 3\r\n"
    assert path.read_bytes() == after
    commit_workspace_path(repo, relative_path=path.name, message="edit")
    result = show_diff(str(repo))
    assert result["ok"], result
    diff = result["data"]["diff_text"]
    assert result["data"]["changed_files"] == [path.name]
    assert "-b = 2\r\n+b = 9\r\n" in diff
    assert "-a = 1" not in diff and "-c = 3" not in diff
    patch = tmp_path / "candidate.patch"
    patch.write_bytes(diff.encode("utf-8"))
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / path.name).write_bytes(before)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    subprocess.run(["git", "apply", "--check", str(patch)], cwd=clean, check=True)
    subprocess.run(["git", "apply", str(patch)], cwd=clean, check=True)
    assert (clean / path.name).read_bytes() == after
