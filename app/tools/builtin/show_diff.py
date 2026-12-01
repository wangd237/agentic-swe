"""查看差异工具实现。"""

from __future__ import annotations

from typing import Any

from app.runtime.git_workspace import diff_since_initial
from app.tools.builtin.common import resolve_repo_path


def show_diff(
    repo_path: str,
    original_repo_path: str | None = None,
    *,
    workspace: Any | None = None,
) -> dict:
    # LocalWorkspace 模式下仅展示 Agent 自身会话变更，绝不读取/修改用户 Git 历史；
    # 无 workspace 时回退到评测用的 git_workspace initial 基线以保持兼容。
    try:
        resolved_repo_path = resolve_repo_path(repo_path)
        command_modified_files: list[str] = []
        if workspace is not None:
            diff_text, changed_files = workspace.diff_agent_changes()
            command_modified_files = list(getattr(workspace, "command_modified_files", []))
        else:
            diff_text, changed_files = diff_since_initial(resolved_repo_path)

        return {
            "ok": True,
            "tool_name": "show_diff",
            "summary": (
                f"共检测到 {len(changed_files)} 个 Agent 变更文件"
                + (
                    f"（另有 {len(command_modified_files)} 个文件曾被终端命令修改，不包含在 Agent diff/undo 范围内）"
                    if command_modified_files
                    else ""
                )
                + "。"
            ),
            "data": {
                "repo_path": str(resolved_repo_path),
                "original_repo_path": original_repo_path,
                "diff_text": diff_text,
                "changed_files": changed_files,
                "command_modified_files": command_modified_files,
                "diff_scope": "agent_edits_only" if workspace is not None else "git_initial",
            },
            "error": None,
        }
    except Exception as error:
        return {
            "ok": False,
            "tool_name": "show_diff",
            "summary": "生成差异时发生异常。",
            "data": {"repo_path": repo_path, "original_repo_path": original_repo_path, "diff_text": ""},
            "error": {"type": "unknown_error", "message": str(error)},
        }
