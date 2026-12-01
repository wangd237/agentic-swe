"""Permission and safety guardrail policy for productized tool execution.

Important security note:
- Restricting `cwd` and file paths to the workspace root is a guardrail against
  accidental edits, NOT an OS-level security sandbox.
- Hard safety boundaries (DENY) cannot be bypassed by `--auto-approve` or
  session-level grants.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal

ApprovalMode = Literal["ask", "auto"]
ApprovalResponse = Literal["allow_once", "allow_session", "deny"]


class PermissionDecision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class PermissionEvaluation:
    decision: PermissionDecision
    reason: str
    scope_key: str | None = None
    hard_boundary: bool = False


READ_ONLY_TOOLS = frozenset({
    "read_file",
    "list_files",
    "grep",
    "search_code",
    "show_diff",
})

WRITE_OR_EXEC_TOOLS = frozenset({
    "edit_file",
    "write_file",
    "undo_last_edit",
    "run_probe",
    "run_tests",
    "run_command",
})

# Commands that are never allowed even under --auto-approve or session grants.
_HARD_DENY_COMMAND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(/|~|\$HOME|\*)(?=\s|$)"), "禁止危险递归删除根目录或主目录"),
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*\s+-[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME|\*)(?=\s|$)"), "禁止危险递归删除根目录或主目录"),
    (re.compile(r"\b(mkfs(\.\w+)?|fdisk|parted|format)\b", re.I), "禁止磁盘格式化或分区命令"),
    (re.compile(r"\bdd\s+if=", re.I), "禁止底层 dd 磁盘写入命令"),
    (re.compile(r"\b(shutdown|reboot|poweroff|halt)\b", re.I), "禁止系统关机或重启命令"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "禁止 Fork Bomb"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sh|bash|zsh|pwsh|powershell)\b", re.I), "禁止远程下载并直接管道执行脚本"),
    (re.compile(r"\b(iwr|invoke-webrequest|irm|invoke-restmethod)\b[^|]*\|\s*(iex|invoke-expression)\b", re.I), "禁止远程下载并直接执行脚本"),
    (re.compile(r"\b(remove-item|ri|del|erase|rd|rmdir)\b[^\n]*(\s+[a-zA-Z]:\\(\s|$)|/\s|$)", re.I), "禁止删除磁盘根目录"),
    # Hard protection for user's Git history and destructive worktree resets
    (re.compile(r"\bgit\b[^\n]*\breset\s+--hard\b", re.I), "禁止擅自执行 git reset --hard 破坏用户工作区或历史"),
    (re.compile(r"\bgit\b[^\n]*\bpush\b[^\n]*(--force|-f\b|--force-with-lease)", re.I), "禁止擅自执行强制 git push"),
    (re.compile(r"\bgit\b[^\n]*\bclean\s+-[a-zA-Z]*f", re.I), "禁止擅自执行 git clean -f 删除未跟踪文件"),
    (re.compile(r"\bgit\b[^\n]*\b(rebase|filter-branch|filter-repo)\b", re.I), "禁止擅自改写用户 Git 历史"),
    (re.compile(r"\bgit\b[^\n]*\bbranch\s+-D\b"), "禁止擅自强制删除用户分支"),
    (re.compile(r"\bgit\b[^\n]*\b(commit|init)\b", re.I), "禁止擅自提交或初始化用户 Git 仓库"),
    (re.compile(r"\bgit\b[^\n]*\bcheckout\s+--\s+\.", re.I), "禁止擅自丢弃用户未提交修改"),
    (re.compile(r"\bgit\b[^\n]*\brestore\s+(\.|--worktree\s+\.)", re.I), "禁止擅自丢弃用户未提交修改"),
)

_SHELL_CHAIN_OR_REDIRECT = re.compile(r"(>>?|\||&&|\|\||;|\$\(|`)")

_READ_ONLY_BASE_COMMANDS = frozenset({
    "pwd",
    "which",
    "where",
})

_READ_ONLY_GIT_SUBCOMMANDS = frozenset({
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
})

_UNSAFE_GIT_FLAGS = frozenset({
    "-c",
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--output",
    "-o",
    "--ext-diff",
})

# Only well-scoped, non-arbitrary test/lint runners are eligible for session-level grants.
# Arbitrary `python -c ...` or compound shell pipelines get scope_key=None (allow_once only).
_SESSION_GRANTABLE_COMMANDS = frozenset({
    "pytest",
    "ruff",
    "mypy",
    "flake8",
    "pyright",
    "black",
    "isort",
    "npm",
    "pnpm",
    "cargo",
    "go",
})

_SESSION_GRANTABLE_PYTHON_MODULES = frozenset({
    "pytest",
    "unittest",
    "ruff",
    "mypy",
    "py_compile",
    "compileall",
})


def _classify_command(command: str) -> PermissionEvaluation:
    """Classify a terminal command.

    Note: Pattern checks are a defense-in-depth guardrail, NOT a security sandbox.
    """
    stripped = command.strip()
    if not stripped:
        return PermissionEvaluation(
            decision=PermissionDecision.DENY,
            reason="空命令不可执行。",
            hard_boundary=True,
        )

    for pattern, reason in _HARD_DENY_COMMAND_PATTERNS:
        if pattern.search(stripped):
            return PermissionEvaluation(
                decision=PermissionDecision.DENY,
                reason=reason,
                hard_boundary=True,
            )

    # Check if purely read-only (only when no shell chaining/redirection is present)
    if not _SHELL_CHAIN_OR_REDIRECT.search(stripped):
        try:
            tokens = shlex.split(stripped, posix=(os.name != "nt"))
        except ValueError:
            tokens = stripped.split()
        if tokens:
            head = Path(tokens[0]).name.lower().removesuffix(".exe")
            if head in _READ_ONLY_BASE_COMMANDS and len(tokens) <= 2:
                return PermissionEvaluation(
                    decision=PermissionDecision.ALLOW,
                    reason="只读环境查询命令自动放行。",
                    scope_key=f"cmd:{head}",
                )
            if head == "git" and len(tokens) >= 2 and tokens[1].lower() in _READ_ONLY_GIT_SUBCOMMANDS:
                if not any(
                    tok in _UNSAFE_GIT_FLAGS or tok.startswith(("--git-dir=", "--work-tree=", "--output="))
                    for tok in tokens[1:]
                ):
                    return PermissionEvaluation(
                        decision=PermissionDecision.ALLOW,
                        reason="只读 git 查询命令自动放行。",
                        scope_key=f"cmd:git {tokens[1].lower()}",
                    )
            if head in {"python", "python3", "pytest"} and len(tokens) == 2 and tokens[1] in {"--version", "-V"}:
                return PermissionEvaluation(
                    decision=PermissionDecision.ALLOW,
                    reason="版本查询命令自动放行。",
                    scope_key=f"cmd:{head} --version",
                )
            scope_key: str | None = None
            if head in _SESSION_GRANTABLE_COMMANDS:
                scope_key = f"cmd:{head}"
            elif (
                head in {"python", "python3"}
                and len(tokens) >= 3
                and tokens[1] == "-m"
                and tokens[2] in _SESSION_GRANTABLE_PYTHON_MODULES
            ):
                scope_key = f"cmd:python -m {tokens[2]}"
            return PermissionEvaluation(
                decision=PermissionDecision.ASK,
                reason=f"执行终端命令需要审批: {stripped[:120]}",
                scope_key=scope_key,
            )

    # Compound shell pipelines / redirections cannot receive broad session grants
    return PermissionEvaluation(
        decision=PermissionDecision.ASK,
        reason=f"执行复合终端命令需要审批（仅支持单次放行）: {stripped[:120]}",
        scope_key=None,
    )


class PermissionPolicy:
    """Enforces safe approval mode, session grants, and non-bypassable boundaries."""

    def __init__(
        self,
        *,
        workspace_root: str | Path,
        approval_mode: ApprovalMode = "ask",
        approver: Callable[[PermissionEvaluation, str, dict[str, Any]], ApprovalResponse] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.approval_mode: ApprovalMode = approval_mode
        self.approver = approver
        self._session_grants: set[str] = set()

    def grant_session(self, scope_key: str) -> None:
        self._session_grants.add(scope_key)

    @property
    def session_grants(self) -> frozenset[str]:
        return frozenset(self._session_grants)

    def _check_path_boundary(self, raw_path: str | None) -> PermissionEvaluation | None:
        if not raw_path:
            return None
        target = (self.workspace_root / raw_path).resolve()
        if not target.is_relative_to(self.workspace_root):
            return PermissionEvaluation(
                decision=PermissionDecision.DENY,
                reason=f"路径超出工作区边界: {raw_path}",
                hard_boundary=True,
            )
        rel_parts = target.relative_to(self.workspace_root).parts
        if ".git" in rel_parts:
            return PermissionEvaluation(
                decision=PermissionDecision.DENY,
                reason=f"禁止直接修改 .git 内部路径: {raw_path}",
                hard_boundary=True,
            )
        return None

    def evaluate(self, tool_name: str, tool_input: dict[str, Any]) -> PermissionEvaluation:
        """Classify a tool call without mutating session grants."""
        # 1. Hard path boundary checks (cannot be bypassed)
        if tool_name in {"edit_file", "write_file"}:
            boundary = self._check_path_boundary(tool_input.get("relative_path"))
            if boundary is not None:
                return boundary
        if tool_name == "run_command":
            cwd = tool_input.get("cwd")
            if cwd:
                target_cwd = (self.workspace_root / cwd).resolve()
                if not target_cwd.is_relative_to(self.workspace_root):
                    return PermissionEvaluation(
                        decision=PermissionDecision.DENY,
                        reason=f"工作目录超出工作区边界: {cwd}",
                        hard_boundary=True,
                    )
            return _classify_command(str(tool_input.get("command", "")))

        # 2. Read-only tools
        if tool_name in READ_ONLY_TOOLS:
            return PermissionEvaluation(
                decision=PermissionDecision.ALLOW,
                reason="只读工具自动放行。",
                scope_key=f"tool:{tool_name}",
            )

        # 3. Write / execution tools
        return PermissionEvaluation(
            decision=PermissionDecision.ASK,
            reason=f"工具 `{tool_name}` 会修改工作区或执行代码，需要审批。",
            scope_key=f"tool:{tool_name}",
        )

    def authorize(self, tool_name: str, tool_input: dict[str, Any]) -> PermissionEvaluation:
        """Evaluate and resolve ASK via session grants, auto-approve, or interactive approver.

        Hard DENY decisions are NEVER bypassed.
        """
        evaluation = self.evaluate(tool_name, tool_input)
        if evaluation.decision is PermissionDecision.DENY:
            return evaluation
        if evaluation.decision is PermissionDecision.ALLOW:
            return evaluation

        # ASK resolution: session grant -> auto mode -> interactive approver -> deny
        if evaluation.scope_key and evaluation.scope_key in self._session_grants:
            return PermissionEvaluation(
                decision=PermissionDecision.ALLOW,
                reason=f"已通过会话级授权放行 ({evaluation.scope_key})。",
                scope_key=evaluation.scope_key,
            )

        if self.approval_mode == "auto":
            return PermissionEvaluation(
                decision=PermissionDecision.ALLOW,
                reason="auto-approve 模式放行（已通过安全边界校验）。",
                scope_key=evaluation.scope_key,
            )

        if self.approver is not None:
            response = self.approver(evaluation, tool_name, tool_input)
            if response == "allow_session":
                if evaluation.scope_key:
                    self._session_grants.add(evaluation.scope_key)
                return PermissionEvaluation(
                    decision=PermissionDecision.ALLOW,
                    reason=f"用户授予会话级权限 ({evaluation.scope_key})。",
                    scope_key=evaluation.scope_key,
                )
            if response == "allow_once":
                return PermissionEvaluation(
                    decision=PermissionDecision.ALLOW,
                    reason="用户单次授权放行。",
                    scope_key=evaluation.scope_key,
                )
            return PermissionEvaluation(
                decision=PermissionDecision.DENY,
                reason="用户拒绝执行该操作。",
                scope_key=evaluation.scope_key,
            )

        return PermissionEvaluation(
            decision=PermissionDecision.DENY,
            reason=f"需要用户审批但当前无交互审批器: {evaluation.reason}",
            scope_key=evaluation.scope_key,
        )
