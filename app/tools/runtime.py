"""Product tool runtime: 9 focused tools backed by LocalWorkspace and PermissionPolicy."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from app.session.session import Session
from app.tools.builtin.edit_file import edit_file
from app.tools.builtin.grep import grep
from app.tools.builtin.list_files import list_files
from app.tools.builtin.read_file import read_file
from app.tools.builtin.run_command import run_command
from app.tools.builtin.run_probe import run_probe
from app.tools.builtin.show_diff import show_diff
from app.tools.builtin.write_file import write_file
from app.tools.permissions import PermissionDecision
from app.verification.test_feedback import evidence_message, probe_verdict, record_test_evidence
from app.workspace import EditConflictError

READ_ONLY_PRODUCT_TOOLS = frozenset({"read_file", "list_files", "grep", "show_diff"})
_TEST_CMD_RE = re.compile(r"\b(pytest|unittest|tox|nox)\b", re.I)


def build_product_tool_definitions(*, include_probe: bool = True) -> list[dict[str, Any]]:
    """Return tool schemas for the general-purpose Coding Agent."""
    tools: list[dict[str, Any]] = [
        {
            "name": "list_files",
            "description": "List files in the repository or a relative subdirectory.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "relative_dir": {"type": "string", "description": "Optional relative subdirectory."},
                    "recursive": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "read_file",
            "description": "Read a file or a specific line range from the repository.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "relative_path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "max_chars": {"type": "integer"},
                },
                "required": ["relative_path"],
            },
        },
        {
            "name": "grep",
            "description": "Search code in the repository using a regex pattern.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path_prefix": {"type": "string"},
                    "glob": {"type": "string"},
                    "max_results": {"type": "integer", "default": 40},
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "edit_file",
            "description": "Replace an exact contiguous substring in a repository file.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "relative_path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                },
                "required": ["relative_path", "old_string", "new_string"],
            },
        },
        {
            "name": "write_file",
            "description": "Create or overwrite a file in the repository.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "relative_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["relative_path", "content"],
            },
        },
        {
            "name": "show_diff",
            "description": "Show unified diff of Agent file edits in the current session.",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "undo_last_edit",
            "description": "Revert the most recent Agent file edit (refuses if modified subsequently by user).",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "run_command",
            "description": (
                "Run a terminal command inside the repository (e.g. pytest, linters, build scripts). "
                "Working directory is constrained to the repository."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "cwd": {"type": "string", "description": "Optional relative subdirectory."},
                    "timeout_sec": {"type": "integer", "default": 60},
                },
                "required": ["command"],
            },
        },
    ]
    if include_probe:
        tools.append(
            {
                "name": "run_probe",
                "description": (
                    "Run a short Python snippet in a disposable copy of the repository using the project's Python "
                    "interpreter to verify hypotheses or edge cases without leaving scratch files."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string"},
                        "timeout_sec": {"type": "integer", "default": 30},
                    },
                    "required": ["code"],
                },
            }
        )
    return tools


def _validate_tool_input(
    tool_name: str,
    tool_input: Any,
    schemas_by_name: dict[str, dict[str, Any]],
) -> str | None:
    """Validate tool arguments against the registered input_schema."""
    schema = schemas_by_name.get(tool_name)
    if schema is None:
        return None
    if not isinstance(tool_input, dict):
        return f"tool input for `{tool_name}` must be a JSON object"
    required = schema.get("required") or []
    for key in required:
        if key not in tool_input or tool_input[key] is None:
            return f"missing required parameter `{key}` for `{tool_name}`"
    props = schema.get("properties") or {}
    for key, value in tool_input.items():
        if key not in props:
            return f"unexpected parameter `{key}` for `{tool_name}`"
        if value is None:
            continue
        expected_type = props[key].get("type")
        if expected_type == "string" and not isinstance(value, str):
            return f"parameter `{key}` for `{tool_name}` must be a string"
        if expected_type == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
            return f"parameter `{key}` for `{tool_name}` must be an integer"
        if expected_type == "boolean" and not isinstance(value, bool):
            return f"parameter `{key}` for `{tool_name}` must be a boolean"
    return None


class ProductToolRuntime:
    """Dispatches product tools with schema validation, permissions, workspace, and error isolation."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._schemas = {
            spec["name"]: spec.get("input_schema", {})
            for spec in build_product_tool_definitions(include_probe=True)
        }
        self._search_cache: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        self._search_cache_generation: int = getattr(session.workspace, "generation", 0)

    def invalidate_search_cache(self) -> None:
        self._search_cache.clear()
        self._search_cache_generation = getattr(self.session.workspace, "generation", 0)

    def _sync_search_cache(self) -> None:
        current_gen = getattr(self.session.workspace, "generation", 0)
        if current_gen != self._search_cache_generation:
            self._search_cache.clear()
            self._search_cache_generation = current_gen

    def execute(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        self.session.total_tool_calls += 1

        if cancel_check is not None and cancel_check():
            return {
                "ok": False,
                "tool_name": tool_name,
                "summary": f"工具 `{tool_name}` 未执行：当前轮次已被用户中断。",
                "data": {"cancelled": True},
                "error": {"type": "cancelled", "message": "Tool execution cancelled by user."},
            }

        validation_error = _validate_tool_input(tool_name, tool_input, self._schemas)
        if validation_error is not None:
            return {
                "ok": False,
                "tool_name": tool_name,
                "summary": f"工具 `{tool_name}` 参数校验失败: {validation_error}",
                "data": {},
                "error": {"type": "schema_validation_error", "message": validation_error},
            }

        try:
            return self._execute_validated(tool_name, tool_input, cancel_check=cancel_check)
        except Exception as exc:
            return {
                "ok": False,
                "tool_name": tool_name,
                "summary": f"工具 `{tool_name}` 执行异常: {type(exc).__name__}: {exc}",
                "data": {},
                "error": {"type": "tool_execution_error", "message": f"{type(exc).__name__}: {exc}"},
            }

    def _execute_validated(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        # Permission check (hard boundaries never bypassed)
        auth = self.session.permission_policy.authorize(tool_name, tool_input)
        if auth.decision is not PermissionDecision.ALLOW:
            return {
                "ok": False,
                "tool_name": tool_name,
                "summary": f"工具 `{tool_name}` 被权限策略拦截: {auth.reason}",
                "data": {"policy_blocked": True, "hard_boundary": auth.hard_boundary},
                "error": {"type": "policy_blocked", "message": auth.reason},
            }

        repo = str(self.session.repo_path)
        ws = self.session.workspace

        if tool_name == "list_files":
            rel_dir = tool_input.get("relative_dir")
            target_root = str((self.session.repo_path / rel_dir).resolve()) if rel_dir else repo
            if rel_dir and not Path(target_root).is_relative_to(self.session.repo_path):
                return {
                    "ok": False,
                    "tool_name": "list_files",
                    "summary": f"路径超出工作区边界: {rel_dir}",
                    "data": {},
                    "error": {"type": "policy_blocked", "message": f"path outside workspace: {rel_dir}"},
                }
            return list_files(
                target_root,
                recursive=bool(tool_input.get("recursive", False)),
            )

        if tool_name == "read_file":
            kwargs: dict[str, Any] = {
                "start_line": tool_input.get("start_line"),
                "end_line": tool_input.get("end_line"),
            }
            if tool_input.get("max_chars") is not None:
                kwargs["max_chars"] = int(tool_input["max_chars"])
            return read_file(repo, tool_input["relative_path"], **kwargs)

        if tool_name == "grep":
            self._sync_search_cache()
            pattern = str(tool_input.get("pattern", ""))
            path_prefix = str(tool_input.get("path_prefix") or "")
            glob = str(tool_input.get("glob") or "")
            max_results = int(tool_input.get("max_results", 40))
            cache_key = (pattern, path_prefix, glob, max_results)
            if cache_key in self._search_cache:
                cached = self._search_cache[cache_key]
                return {
                    "ok": True,
                    "tool_name": "grep",
                    "summary": f"重复 grep 查询已拦截（上次命中 {cached['data'].get('match_count', 0)} 处）；请换关键词或直接 read_file。",
                    "data": {"duplicate_search": True, "match_files": cached["data"].get("match_files", [])},
                    "error": None,
                }
            result = grep(
                repo,
                pattern,
                path_prefix=tool_input.get("path_prefix"),
                glob=tool_input.get("glob"),
                max_results=max_results,
            )
            if result.get("ok"):
                self._search_cache[cache_key] = result
            return result

        if tool_name == "edit_file":
            rel_path = tool_input["relative_path"]
            pre = ws.begin_agent_edit(rel_path)
            result = edit_file(
                repo,
                rel_path,
                tool_input["old_string"],
                tool_input["new_string"],
            )
            if result.get("ok"):
                rec = ws.finish_agent_edit(pre, tool_name="edit_file")
                self.invalidate_search_cache()
                if rec is not None:
                    result.setdefault("data", {})["edit_id"] = rec.edit_id
                    result["data"]["workspace_generation"] = ws.generation
            return result

        if tool_name == "write_file":
            rel_path = tool_input["relative_path"]
            pre = ws.begin_agent_edit(rel_path)
            result = write_file(repo, rel_path, tool_input["content"])
            if result.get("ok"):
                rec = ws.finish_agent_edit(pre, tool_name="write_file")
                self.invalidate_search_cache()
                if rec is not None:
                    result.setdefault("data", {})["edit_id"] = rec.edit_id
                    result["data"]["workspace_generation"] = ws.generation
            return result

        if tool_name == "show_diff":
            return show_diff(repo, workspace=ws)

        if tool_name == "undo_last_edit":
            try:
                rec = ws.undo_last_edit()
                self.invalidate_search_cache()
                return {
                    "ok": True,
                    "tool_name": "undo_last_edit",
                    "summary": f"已撤销 Agent 对 {rec.relative_path} 的最近一次修改 (edit_id={rec.edit_id})。",
                    "data": {
                        "reverted_file": rec.relative_path,
                        "edit_id": rec.edit_id,
                        "workspace_generation": ws.generation,
                    },
                    "error": None,
                }
            except (EditConflictError, RuntimeError, ValueError) as exc:
                return {
                    "ok": False,
                    "tool_name": "undo_last_edit",
                    "summary": str(exc),
                    "data": {"conflict": isinstance(exc, EditConflictError)},
                    "error": {
                        "type": "edit_conflict" if isinstance(exc, EditConflictError) else "undo_error",
                        "message": str(exc),
                    },
                }

        if tool_name == "run_command":
            exec_gen = getattr(ws, "generation", 0)
            timeout_sec = int(tool_input.get("timeout_sec", self.session.config.default_command_timeout_sec))
            result = run_command(
                repo,
                command=str(tool_input["command"]),
                cwd=tool_input.get("cwd"),
                timeout_sec=timeout_sec,
                max_output_chars=self.session.config.max_tool_output_chars,
                permission_policy=None,  # already authorized above
                env_resolver=self.session.env_resolver,
                workspace=ws,
                spill_dir=self.session.tool_outputs_dir,
                cancel_check=cancel_check,
            )
            if (result.get("data") or {}).get("command_changes"):
                self.invalidate_search_cache()
            if _TEST_CMD_RE.search(str(tool_input["command"])):
                evidence = record_test_evidence(
                    self.session.state,
                    result,
                    scope="command",
                    generation=exec_gen,
                )
                result["evidence"] = evidence
                result["model_text"] = evidence_message(evidence, changed_files=ws.agent_changed_files())
            return result

        if tool_name == "run_probe":
            exec_gen = getattr(ws, "generation", 0)
            result = run_probe(
                repo,
                code=str(tool_input["code"]),
                timeout_sec=int(tool_input.get("timeout_sec", 30)),
                test_command=self.session.config.explicit_test_command,
                cancel_check=cancel_check,
                exclude_dirs=self.session.config.probe_exclude_dirs,
            )
            evidence = record_test_evidence(
                self.session.state,
                result,
                scope="probe",
                generation=exec_gen,
            )
            result["evidence"] = evidence
            result["probe_verdict"] = probe_verdict(result, evidence)
            result["model_text"] = evidence_message(evidence, changed_files=ws.agent_changed_files())
            return result

        return {
            "ok": False,
            "tool_name": tool_name,
            "summary": f"未知工具: {tool_name}",
            "data": {},
            "error": {"type": "unknown_tool", "message": f"unknown tool: {tool_name}"},
        }

    @staticmethod
    def format_result_for_model(result: dict[str, Any]) -> str:
        if result.get("model_text"):
            return str(result["model_text"])
        return json.dumps(
            {
                "ok": result.get("ok"),
                "tool_name": result.get("tool_name"),
                "summary": result.get("summary"),
                "data": result.get("data"),
                "error": result.get("error"),
            },
            ensure_ascii=False,
        )
