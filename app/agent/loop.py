"""Unified general-purpose Coding Agent loop (LLM -> Tool Call -> Observation)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Callable

from app.agent.convergence import AutonomousConvergenceMonitor
from app.context.manager import ContextManager
from app.llm.client import OpenAICompatibleChatClient
from app.llm.prompts import build_general_system_prompt
from app.session.session import Session
from app.tools.runtime import (
    READ_ONLY_PRODUCT_TOOLS,
    ProductToolRuntime,
    build_product_tool_definitions,
)

WRITE_TOOLS = frozenset({"edit_file", "write_file", "undo_last_edit"})


@dataclass
class TurnResult:
    final_text: str
    turns_used: int
    stopped_reason: str
    elapsed_sec: float
    changed_files: list[str] = field(default_factory=list)
    command_modified_files: list[str] = field(default_factory=list)
    llm_calls: int = 0
    total_tokens: int = 0
    convergence_metrics: dict[str, Any] = field(default_factory=dict)


class AgentLoop:
    """Core multi-turn agent loop decoupled from benchmark schemas and forced finalization."""

    def __init__(
        self,
        session: Session,
        *,
        client: Any | None = None,
        system_prompt: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_runtime: Any | None = None,
    ) -> None:
        self.session = session
        self.client = client or OpenAICompatibleChatClient(session.config.llm)
        self.system_prompt = system_prompt or build_general_system_prompt(
            repo_path=str(session.repo_path)
        )
        self.tools = (
            tools
            if tools is not None
            else build_product_tool_definitions(
                include_probe=session.config.enable_proactive_verification
            )
        )
        self.tool_runtime = tool_runtime or ProductToolRuntime(session)
        self.context = ContextManager(
            context_window_tokens=session.config.llm.context_window_tokens,
            reserve_tokens=session.config.llm.reserve_tokens,
            trigger_tokens=session.config.llm.compaction_trigger_tokens,
            max_context_chars=session.config.llm.max_context_chars,
            max_tool_chars=session.config.max_tool_output_chars,
        )

    @staticmethod
    def _normalize_blocks(response: dict[str, Any]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for block in response.get("content", []):
            btype = block.get("type")
            if btype == "text":
                normalized.append({"type": "text", "text": str(block.get("text", ""))})
            elif btype == "tool_use":
                normalized.append(
                    {
                        "type": "tool_use",
                        "id": str(block.get("id", "")),
                        "name": str(block.get("name", "")),
                        "input": block.get("input", {}) if isinstance(block.get("input"), dict) else {},
                    }
                )
        return normalized

    @staticmethod
    def _extract_text(blocks: list[dict[str, Any]]) -> str:
        return "\n".join(b["text"] for b in blocks if b.get("type") == "text" and b.get("text")).strip()

    @staticmethod
    def _usage_ints(response: dict[str, Any]) -> tuple[int | None, int | None]:
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return None, None
        total = usage.get("total_tokens")
        prompt = usage.get("prompt_tokens")
        try:
            total_int = int(total) if total is not None else None
        except (TypeError, ValueError):
            total_int = None
        try:
            prompt_int = int(prompt) if prompt is not None else None
        except (TypeError, ValueError):
            prompt_int = None
        return total_int, prompt_int

    def _execute_tool_calls(
        self,
        tool_uses: list[dict[str, Any]],
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Run read-only batches concurrently; execute writes/commands sequentially with cancellation."""
        if len(tool_uses) > 1 and all(tu["name"] in READ_ONLY_PRODUCT_TOOLS for tu in tool_uses):
            results: dict[int, dict[str, Any]] = {}
            with ThreadPoolExecutor(max_workers=min(4, len(tool_uses))) as pool:
                futures = {
                    pool.submit(
                        self.tool_runtime.execute,
                        tu["name"],
                        tu["input"],
                        cancel_check=cancel_check,
                    ): idx
                    for idx, tu in enumerate(tool_uses)
                }
                for fut in as_completed(futures):
                    idx = futures[fut]
                    results[idx] = fut.result()
            return [(tool_uses[i], results[i]) for i in range(len(tool_uses))]

        executed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for tu in tool_uses:
            if cancel_check is not None and cancel_check():
                executed.append(
                    (
                        tu,
                        {
                            "ok": False,
                            "tool_name": tu["name"],
                            "summary": f"工具 `{tu['name']}` 未执行：当前轮次已被用户中断。",
                            "data": {"cancelled": True},
                            "error": {"type": "cancelled", "message": "Cancelled by user."},
                        },
                    )
                )
                continue
            executed.append(
                (tu, self.tool_runtime.execute(tu["name"], tu["input"], cancel_check=cancel_check))
            )
        return executed

    def run_turn(
        self,
        user_message: str,
        *,
        stream: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> TurnResult:
        """Process one user request across up to `config.max_turns` internal tool-call steps."""
        started = perf_counter()
        if callable(getattr(self.tool_runtime, "invalidate_search_cache", None)):
            self.tool_runtime.invalidate_search_cache()
        self.session.messages.append({"role": "user", "content": user_message})
        self.session.sync_messages(reason="user_message")
        self.session.emit("user_message", text=user_message)

        monitor = (
            AutonomousConvergenceMonitor(
                max_iterations=self.session.config.max_turns,
                wall_clock_budget_sec=self.session.config.wall_clock_budget_sec,
            )
            if self.session.config.enable_autonomous_convergence
            else None
        )

        last_verified_gen: int | None = None
        last_verified_exit: int | None = None
        has_repro = False
        turn_llm_calls = 0
        turn_tokens = 0
        final_text = ""
        stopped_reason = "max_turns"
        turns_used = 0

        for step_idx in range(self.session.config.max_turns):
            if cancel_check is not None and cancel_check():
                stopped_reason = "cancelled"
                break

            turns_used = step_idx + 1
            compacted, did_compact = self.context.compact_if_needed(self.session.messages)
            if did_compact:
                self.session.messages = compacted
                self.session.sync_messages(reason="context_compaction")
                self.session.emit("context_compaction", message_count=len(self.session.messages))

            if stream and callable(getattr(self.client, "create_message_stream", None)):
                response = self.client.create_message_stream(
                    system_prompt=self.system_prompt,
                    messages=self.session.messages,
                    tools=self.tools,
                    on_text_delta=lambda delta: self.session.emit(
                        "text_delta", text=delta, step=turns_used
                    ),
                    cancel_check=cancel_check,
                )
            else:
                response = self.client.create_message(
                    system_prompt=self.system_prompt,
                    messages=self.session.messages,
                    tools=self.tools,
                )
            turn_llm_calls += 1
            self.session.total_llm_calls += 1
            total_tok, prompt_tok = self._usage_ints(response)
            if total_tok is not None:
                turn_tokens += total_tok
                self.session.total_tokens += total_tok
            if prompt_tok is not None:
                self.session.prompt_tokens += prompt_tok
                self.context.record_prompt_usage(self.session.messages, prompt_tok)

            if response.get("cancelled") or (cancel_check is not None and cancel_check()):
                partial = self._extract_text(self._normalize_blocks(response))
                if partial:
                    final_text = partial
                    self.session.messages.append(
                        {"role": "assistant", "content": [{"type": "text", "text": partial}]}
                    )
                    self.session.sync_messages(reason="assistant_cancelled")
                stopped_reason = "cancelled"
                self.session.record_turn_metrics(
                    {
                        "step": turns_used,
                        "stopped_reason": stopped_reason,
                        "elapsed_sec": round(perf_counter() - started, 3),
                        "llm_calls": self.session.total_llm_calls,
                        "total_tokens": self.session.total_tokens,
                        "workspace_generation": getattr(self.session.workspace, "generation", 0),
                    }
                )
                break

            blocks = self._normalize_blocks(response)
            text = self._extract_text(blocks)
            tool_uses = [b for b in blocks if b.get("type") == "tool_use"]

            self.session.messages.append({"role": "assistant", "content": blocks})
            self.session.sync_messages(reason="assistant_message")
            if text:
                final_text = text
                self.session.emit("assistant_text", text=text, step=turns_used)

            if not tool_uses:
                stopped_reason = "completed"
                self.session.record_turn_metrics(
                    {
                        "step": turns_used,
                        "stopped_reason": stopped_reason,
                        "elapsed_sec": round(perf_counter() - started, 3),
                        "llm_calls": self.session.total_llm_calls,
                        "total_tokens": self.session.total_tokens,
                        "workspace_generation": getattr(self.session.workspace, "generation", 0),
                    }
                )
                break

            for tu in tool_uses:
                self.session.emit("tool_call", name=tu["name"], input=tu["input"], step=turns_used)

            executed = self._execute_tool_calls(tool_uses, cancel_check=cancel_check)
            tool_result_blocks: list[dict[str, Any]] = []
            turn_had_write = False
            turn_probe_outcomes: list[str] = []
            any_tool_cancelled = False
            ws = self.session.workspace

            for tu, res in executed:
                name = tu["name"]
                if (res.get("data") or {}).get("cancelled"):
                    any_tool_cancelled = True
                if name in WRITE_TOOLS and res.get("ok"):
                    turn_had_write = True
                if name == "run_command" and res.get("evidence") is not None:
                    ev = res["evidence"]
                    exit_code = ev.get("exit_code")
                    last_verified_gen = ev.get("workspace_generation")
                    last_verified_exit = exit_code
                    if exit_code not in (None, 0):
                        has_repro = True
                if name == "run_probe":
                    verdict = str(res.get("probe_verdict") or "unknown")
                    turn_probe_outcomes.append(verdict)
                    if verdict == "failed":
                        has_repro = True

                self.session.emit(
                    "tool_result",
                    name=name,
                    ok=bool(res.get("ok")),
                    summary=str(res.get("summary", "")),
                    step=turns_used,
                )
                tool_result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tu["id"],
                        "content": self.tool_runtime.format_result_for_model(res),
                    }
                )

            # Advisory convergence & budget status (only append state/checkpoints when relevant)
            if monitor is not None:
                elapsed_now = perf_counter() - started
                ws_gen = getattr(ws, "generation", 0)
                changed = ws.agent_changed_files() if hasattr(ws, "agent_changed_files") else []
                state_line, checkpoints = monitor.observe_turn(
                    iteration_index=step_idx,
                    workspace_generation=ws_gen,
                    has_reproduction_evidence=has_repro,
                    modified_files=changed,
                    last_full_verified_generation=last_verified_gen,
                    last_full_verified_exit_code=last_verified_exit,
                    unresolved_probes_count=0,
                    turn_had_write=turn_had_write,
                    turn_probe_outcomes=turn_probe_outcomes,
                    elapsed_sec=elapsed_now,
                )
                suffix_parts = [state_line] + [cp["message"] for cp in checkpoints]
                if tool_result_blocks:
                    tool_result_blocks[-1]["content"] = (
                        tool_result_blocks[-1]["content"] + "\n\n" + "\n".join(suffix_parts)
                    )

            self.session.messages.append({"role": "user", "content": tool_result_blocks})
            self.session.messages = self.context.microcompact(self.session.messages)
            self.session.sync_messages(reason="tool_results")
            if any_tool_cancelled or (cancel_check is not None and cancel_check()):
                stopped_reason = "cancelled"
                self.session.record_turn_metrics(
                    {
                        "step": turns_used,
                        "stopped_reason": stopped_reason,
                        "elapsed_sec": round(perf_counter() - started, 3),
                        "llm_calls": self.session.total_llm_calls,
                        "total_tokens": self.session.total_tokens,
                        "workspace_generation": getattr(ws, "generation", 0),
                    }
                )
                break
            self.session.record_turn_metrics(
                {
                    "step": turns_used,
                    "elapsed_sec": round(perf_counter() - started, 3),
                    "llm_calls": self.session.total_llm_calls,
                    "total_tokens": self.session.total_tokens,
                    "workspace_generation": getattr(ws, "generation", 0),
                    "convergence": monitor.metrics() if monitor is not None else None,
                }
            )

        elapsed = round(perf_counter() - started, 3)
        ws = self.session.workspace
        changed_files = ws.agent_changed_files() if hasattr(ws, "agent_changed_files") else []
        cmd_files = list(getattr(ws, "command_modified_files", []))
        result = TurnResult(
            final_text=final_text,
            turns_used=turns_used,
            stopped_reason=stopped_reason,
            elapsed_sec=elapsed,
            changed_files=changed_files,
            command_modified_files=cmd_files,
            llm_calls=turn_llm_calls,
            total_tokens=turn_tokens,
            convergence_metrics=monitor.metrics() if monitor is not None else {},
        )
        self.session.emit("turn_complete", result=result)
        return result
