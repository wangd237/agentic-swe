"""LLM agent 工具执行器。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.core.policy_config import PolicyConfig
from app.runtime.git_workspace import commit_workspace_path, undo_last_workspace_commit
from app.tools.builtin.edit_file import edit_file
from app.tools.builtin.grep import grep
from app.tools.builtin.list_files import list_files
from app.tools.builtin.python_repl import python_repl
from app.tools.builtin.read_file import read_file
from app.tools.builtin.run_tests import run_tests
from app.tools.builtin.run_probe import run_probe
from app.tools.builtin.search_code import search_code
from app.tools.builtin.show_diff import show_diff
from app.tools.builtin.write_file import write_file
from app.tools.registry import get_tool_registry

SCRATCH_FILE_NAMES = {"debug.py", "tmp.py", "scratch.py", "probe.py"}
SCRATCH_FILE_REJECTION_MESSAGE = (
    "Temporary debug/probe files are not supported in this agent workspace. "
    "Do not create debug.py/tmp.py/scratch.py/probe.py; use read_file, grep, "
    "run_tests failure output, and edit_file on the target source file instead."
)


class ToolExecutor:
    """Execute registered tools; phase permission checks remain in ToolPolicy."""

    def __init__(
        self,
        *,
        repo_path: str | Path,
        original_repo_path: str | Path,
        policy_config: PolicyConfig,
        test_command: str,
        code_intelligence_backend: Any | None = None,
    ) -> None:
        self.repo_path = str(repo_path)
        self.original_repo_path = str(original_repo_path)
        self.policy_config = policy_config
        self.test_command = test_command
        self.code_intelligence_backend = code_intelligence_backend
        self.tool_registry = get_tool_registry()
        for tool in self.tool_registry.all_specs():
            if not callable(getattr(self, tool.handler_name, None)):
                raise ValueError(f"Missing handler for registered tool: {tool.name}")
        # 搜索去重缓存：同一 (pattern/query, glob) 的重复搜索直接返回提醒，
        # 不再消耗 token 重跑。背景：jsonschema#1328 run3 中同一 pattern
        # `ErrorTree|_contents` 在相同 glob 下搜了 2 次、不同 glob 下共 4 次。
        self._search_cache: dict[tuple[str, str, str, str, int], dict[str, Any]] = {}

    def _search_cache_key(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> tuple[str, str, str, str, int] | None:
        """Only identical search scopes and limits count as duplicates."""
        if tool_name not in {"search_code", "grep", "search_graph"}:
            return None
        query = str(
            tool_input.get("query") or tool_input.get("pattern") or tool_input.get("symbol_name") or ""
        ).strip()
        if not query:
            return None
        glob = str(tool_input.get("glob") or "").strip()
        prefix = str(tool_input.get("path_prefix") or "").strip().replace("\\", "/").rstrip("/")
        default_limit = 20 if tool_name == "grep" else (10 if tool_name == "search_graph" else 50)
        limit = int(tool_input.get("max_results", default_limit))
        return (tool_name, query if tool_name == "search_code" else query.casefold(), glob, prefix, limit)

    def _remember_search_result(
        self,
        cache_key: tuple[str, str, str, str, int] | None,
        result: dict[str, Any],
    ) -> None:
        """成功的搜索结果进缓存，供重复调用拦截。"""
        if cache_key is None or not result.get("ok", False):
            return
        self._search_cache[cache_key] = result

    def _duplicate_search_result(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        cached_result: dict[str, Any],
    ) -> dict[str, Any]:
        """重复搜索的返回结果：携带上次命中文件，提醒模型换策略。"""
        match_files = cached_result.get("data", {}).get("match_files", [])
        return {
            "ok": True,
            "tool_name": tool_name,
            "summary": (
                f"重复搜索被拦截：完全相同的 {tool_name} 查询已执行过。"
                f"上次命中 {len(match_files)} 个文件。"
                "请换关键词、换 glob 范围，或直接 read_file 已命中的文件。"
            ),
            "data": {
                "duplicate_search": True,
                "previous_match_files": match_files[:10],
                "previous_match_count": cached_result.get("data", {}).get("match_count", len(match_files)),
                "tool_input": tool_input,
            },
            "error": None,
        }

    def execute(self, tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
        """执行单次工具调用。"""

        # 搜索去重：完全相同的 (工具, pattern, glob) 直接拦截，不重跑。
        cache_key = self._search_cache_key(tool_name, tool_input)
        if cache_key is not None:
            cached = self._search_cache.get(cache_key)
            if cached is not None:
                return self._duplicate_search_result(tool_name, tool_input, cached)

        try:
            spec = self.tool_registry.get(tool_name)
            if spec is None:
                return self._tool_error_result(
                    tool_name=tool_name,
                    tool_input=tool_input,
                    error_type="unknown_tool",
                    message=f"未知工具：{tool_name}",
                )
            handler = getattr(self, spec.handler_name)
            result = handler(tool_input)
            self._remember_search_result(cache_key, result)
            return result
        except Exception as error:
            return self._tool_error_result(
                tool_name=tool_name,
                tool_input=tool_input,
                error_type="tool_exception",
                message=str(error),
            )

    def _handle_list_files(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return list_files(self.repo_path, recursive=bool(tool_input.get("recursive", True)))

    def _handle_search_code(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return search_code(
            self.repo_path,
            query=str(tool_input.get("query", "")),
            glob=tool_input.get("glob"),
            max_results=int(tool_input.get("max_results", 50)),
            path_prefix=tool_input.get("path_prefix"),
        )

    def _handle_grep(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return grep(
            self.repo_path,
            pattern=str(tool_input.get("pattern", "")),
            glob=tool_input.get("glob"),
            max_results=int(tool_input.get("max_results", 20)),
            path_prefix=tool_input.get("path_prefix"),
        )

    def _handle_read_file(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return read_file(
            self.repo_path,
            relative_path=str(tool_input.get("relative_path", "")),
            max_chars=int(tool_input.get("max_chars", 6000)),
            start_line=(
                int(tool_input["start_line"])
                if tool_input.get("start_line") is not None
                else None
            ),
            end_line=(
                int(tool_input["end_line"])
                if tool_input.get("end_line") is not None
                else None
            ),
            start_char=int(tool_input.get("start_char", 0)),
        )

    def _handle_run_tests(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return run_tests(
            self.repo_path,
            command=self.test_command,
            timeout_sec=int(tool_input.get("timeout_sec", 120)),
            additional_pytest_flags=[
                *self.policy_config.pytest_additional_flags,
                *(["-rfEp"] if self.policy_config.reflection_mode == "evidence" else []),
            ],
        )

    def _handle_run_probe(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        if not self.policy_config.enable_proactive_verification:
            return self._tool_error_result(tool_name="run_probe", tool_input=tool_input, error_type="probe_disabled", message="Proactive verification disabled.")
        return run_probe(self.repo_path, code=tool_input["code"], timeout_sec=tool_input.get("timeout_sec", 30), test_command=self.test_command)

    def _handle_python_repl(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return python_repl(expression=str(tool_input.get("expression", "")))

    def _handle_write_file(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        relative_path = str(tool_input.get("relative_path", ""))
        if self._is_scratch_file(relative_path):
            return self._tool_error_result(
                tool_name="write_file",
                tool_input=tool_input,
                error_type="scratch_file_not_allowed",
                message=SCRATCH_FILE_REJECTION_MESSAGE,
            )
        result = write_file(
            self.repo_path,
            relative_path=relative_path,
            content=str(tool_input.get("content", "")),
        )
        if result.get("ok"):
            result = result | {
                "commit": self._commit_write(
                    tool_name="write_file",
                    relative_path=relative_path,
                )
            }
        return result

    def _handle_edit_file(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        relative_path = str(tool_input.get("relative_path", ""))
        result = edit_file(
            self.repo_path,
            relative_path=relative_path,
            old_string=str(tool_input.get("old_string", "")),
            new_string=str(tool_input.get("new_string", "")),
        )
        if result.get("ok"):
            result = result | {
                "commit": self._commit_write(
                    tool_name="edit_file",
                    relative_path=relative_path,
                )
            }
        return result

    def _handle_show_diff(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return show_diff(self.repo_path, original_repo_path=self.original_repo_path)

    def _handle_undo(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return self._undo_last_write()

    def _handle_search_graph(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        return self._execute_search_graph(tool_input)

    @staticmethod
    def _tool_error_result(
        *,
        tool_name: str,
        tool_input: dict[str, Any],
        error_type: str,
        message: str,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "tool_name": tool_name,
            "summary": f"工具调用失败：{message}",
            "data": {
                "tool_input": tool_input,
            },
            "error": {
                "type": error_type,
                "message": message,
            },
        }

    def _commit_write(self, *, tool_name: str, relative_path: str) -> dict[str, str]:
        normalized_relative_path = str(relative_path).replace("\\", "/")
        commit_hash = commit_workspace_path(
            self.repo_path,
            relative_path=normalized_relative_path,
            message=f"{tool_name}: {normalized_relative_path}",
        )
        return {
            "hash": commit_hash,
            "message": f"{tool_name}: {normalized_relative_path}",
            "relative_path": normalized_relative_path,
        }

    @staticmethod
    def _is_scratch_file(relative_path: str) -> bool:
        normalized_relative_path = str(relative_path).replace("\\", "/")
        return normalized_relative_path.split("/")[-1] in SCRATCH_FILE_NAMES

    def _undo_last_write(self) -> dict[str, Any]:
        try:
            reverted_commit = undo_last_workspace_commit(self.repo_path)
        except RuntimeError as error:
            return {
                "ok": False,
                "tool_name": "undo",
                "summary": "没有可回滚的写操作。",
                "data": {"reverted_files": []},
                "error": {
                    "type": "no_commit",
                    "message": str(error),
                },
            }

        return {
            "ok": True,
            "tool_name": "undo",
            "summary": "已回滚最近一次写操作。",
            "data": {
                "reverted_commit": reverted_commit,
                "reverted_files": [],
            },
            "error": None,
        }

    def _execute_search_graph(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        name_pattern = str(tool_input.get("symbol_name", tool_input.get("name_pattern", ""))).strip()
        if not name_pattern:
            return self._tool_error_result(
                tool_name="search_graph",
                tool_input=tool_input,
                error_type="invalid_query",
                message="symbol_name is required for search_graph (e.g. symbol_name='Option' or symbol_name='_bind_to_schema').",
            )
        max_results = int(tool_input.get("max_results", 10))
        return self.code_intelligence_backend.search_graph_query(
            name_pattern=name_pattern,
            max_results=max_results,
        )

    @staticmethod
    def summarize_for_model(result: dict[str, Any], *, max_chars: int) -> str:
        """把工具结果压成适合回喂给模型的文本。"""

        tool_name = result.get("tool_name")
        payload: dict[str, Any] = {
            "ok": result.get("ok", False),
            "tool_name": tool_name,
            "summary": result.get("summary", ""),
            "error": result.get("error"),
        }
        data = result.get("data", {})

        if tool_name in {"run_tests", "run_probe"} and "test_observation" in result:
            from app.verification.test_feedback import evidence_message
            return evidence_message(result["test_observation"])

        if tool_name == "run_tests" and result.get("ok", False):
            payload["data"] = {
                "exit_code": data.get("exit_code"),
                "duration_sec": data.get("duration_sec"),
            }
            return ToolExecutor._json_for_model(payload, max_chars=max_chars)

        failure_summary = result.get("data", {}).get("failure_summary")
        if tool_name == "run_tests" and failure_summary and not result.get("ok", False):
            payload["failure_summary"] = ToolExecutor._compact_failure_summary_for_model(failure_summary)
            payload["exit_code"] = data.get("exit_code")
            return ToolExecutor._json_for_model(
                payload,
                max_chars=max(max_chars, 12000 if "context_diff" in failure_summary else max_chars),
            )

        if tool_name == "read_file" and result.get("ok", False):
            # The read tool already paginates at a hard limit. Never re-truncate
            # a requested slice based on the size of its original file.
            payload["data"] = {
                key: data.get(key)
                for key in (
                    "relative_path", "line_count", "start_line", "end_line",
                    "char_count", "returned_line_count", "returned_start_line",
                    "returned_end_line", "next_start_line", "next_start_char",
                    "partial_line", "effective_max_chars", "truncated", "content",
                )
                if key in data
            }
            # Preserve the entire tool response as valid JSON. This is bounded
            # by read_file.MAX_READ_CHARS, rather than a separate size heuristic.
            return json.dumps(payload, ensure_ascii=False)

        if tool_name == "list_files" and result.get("ok", False):
            payload["data"] = {
                "recursive": data.get("recursive"),
                "count": data.get("count"),
                "files": data.get("files", []),
            }
            return ToolExecutor._json_for_model(payload, max_chars=max(max_chars, 8000))

        if tool_name in {"search_code", "grep", "search_graph"} and result.get("ok", False):
            matches = data.get("matches", [])[:50]
            match_files = list(data.get("match_files", []))
            payload["data"] = {
                "query": data.get("query") or data.get("pattern"),
                "glob": data.get("glob"),
                "path_prefix": data.get("path_prefix"),
                "match_count": data.get("match_count", len(matches)),
                "match_files": match_files,
                "matches": matches,
                "truncated": data.get("truncated", False),
                "truncated_matches": max(
                    int(data.get("match_count", len(data.get("matches", [])))) - len(matches), 0
                ),
            }
            # Preserve parseable JSON instead of cutting a match in the middle.
            serialized = json.dumps(payload, ensure_ascii=False)
            while matches and len(serialized) > max_chars:
                matches = matches[:-1]
                payload["data"]["matches"] = matches
                payload["data"]["truncated_matches"] = max(
                    int(payload["data"]["match_count"]) - len(matches), 0
                )
                serialized = json.dumps(payload, ensure_ascii=False)
            while match_files and len(serialized) > max_chars:
                match_files = match_files[:-1]
                payload["data"]["match_files"] = match_files
                serialized = json.dumps(payload, ensure_ascii=False)
            return serialized if len(serialized) <= max_chars else ToolExecutor._json_for_model(
                payload, max_chars=max_chars
            )

        if tool_name == "python_repl" and result.get("ok", False):
            payload["data"] = {
                "expression": data.get("expression"),
                "result_repr": data.get("result_repr"),
                "result_type": data.get("result_type"),
                "truncated": data.get("truncated", False),
            }
            return ToolExecutor._json_for_model(payload, max_chars=max_chars)

        if tool_name == "show_diff" and result.get("ok", False):
            diff_text = str(data.get("diff_text", ""))
            payload["data"] = {
                "changed_files": data.get("changed_files", []),
                "diff_char_count": len(diff_text),
                "diff_text": diff_text,
                "truncated": False,
            }
            compact_limit = min(max_chars, 6000)
            if len(diff_text) > compact_limit:
                payload["data"]["diff_text"] = (
                    diff_text[:compact_limit]
                    + "\n...<diff truncated; use read_file on changed files for exact context>"
                )
                payload["data"]["truncated"] = True
            return ToolExecutor._json_for_model(payload, max_chars=max(max_chars, compact_limit + 1000))

        if tool_name == "edit_file" and not result.get("ok", False):
            similar_contexts = data.get("similar_contexts", [])[:3]
            payload["data"] = {
                "relative_path": data.get("relative_path"),
                "replacement_count": data.get("replacement_count"),
                "old_length": data.get("old_length"),
                "new_length": data.get("new_length"),
                "recommended_next_old_string": (
                    similar_contexts[0].get("suggested_old_string")
                    if similar_contexts and isinstance(similar_contexts[0], dict)
                    else None
                ),
                "similar_contexts": similar_contexts,
                "matches": data.get("matches", [])[:3],
            }
            return ToolExecutor._json_for_model(payload, max_chars=max(max_chars, 6000))

        if tool_name in {"write_file", "edit_file", "undo"} and result.get("ok", False):
            compact_data = {
                key: value
                for key, value in data.items()
                if key not in {"content", "old_content", "new_content"}
            }
            payload["data"] = compact_data
            if "commit" in result:
                payload["commit"] = result["commit"]
            relative_path = str(compact_data.get("relative_path", "")).replace("\\", "/")
            if tool_name == "write_file" and ToolExecutor._is_scratch_file(relative_path):
                payload["scratch_file_warning"] = (
                    "Temporary debug/probe files are not supported. Use read_file, grep, "
                    "run_tests failure output, and edit_file on the target source file instead."
                )
            return ToolExecutor._json_for_model(payload, max_chars=max_chars)

        return ToolExecutor._json_for_model(result, max_chars=max_chars)

    @staticmethod
    def _json_for_model(payload: dict[str, Any], *, max_chars: int) -> str:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(text) <= max_chars:
            return text
        return f"{text[:max_chars]}\n...<truncated>"

    @staticmethod
    def _compact_failure_summary_for_model(failure_summary: dict[str, Any]) -> dict[str, Any]:
        compact_summary = {
            "short_summary": failure_summary.get("short_summary", ""),
            "failed_tests": failure_summary.get("failed_tests", []),
            "assertion_lines": failure_summary.get("assertion_lines", []),
            "locations": failure_summary.get("locations", []),
            "exception": failure_summary.get("exception", {}),
            "possible_symbols": failure_summary.get("possible_symbols", []),
        }
        if "context_diff" in failure_summary:
            compact_summary["context_diff_changed_files"] = failure_summary.get(
                "context_diff_changed_files",
                [],
            )
            compact_summary["context_diff"] = failure_summary.get("context_diff", "")
        if "output_excerpt" in failure_summary:
            compact_summary["output_excerpt"] = failure_summary.get("output_excerpt", "")
        if "guided_search" in failure_summary:
            compact_summary["guided_search"] = failure_summary.get("guided_search", [])
        if "guided_search_skipped" in failure_summary:
            compact_summary["guided_search_skipped"] = failure_summary.get("guided_search_skipped", [])
        return compact_summary
