"""Standalone context window manager with token calibration and pairing-safe compaction."""

from __future__ import annotations

from typing import Any, Callable

from app.llm.context import AgentContextMixin


class ContextManager:
    """Manages micro-compaction, token estimation, and history compaction."""

    def __init__(
        self,
        *,
        context_window_tokens: int = 1_000_000,
        reserve_tokens: int = 16_000,
        trigger_tokens: int | None = None,
        max_context_chars: int = 80_000,
        max_tool_chars: int = 8_000,
        keep_recent: int = 4,
    ) -> None:
        self.context_window_tokens = context_window_tokens
        self.reserve_tokens = reserve_tokens
        self.trigger_tokens = trigger_tokens
        self.max_context_chars = max_context_chars
        self.max_tool_chars = max_tool_chars
        self.keep_recent = keep_recent
        self.measured_prompt_tokens: int | None = None
        self.measured_message_chars: int | None = None
        self.compaction_count = 0

    def record_prompt_usage(self, messages: list[dict[str, Any]], prompt_tokens: int | None) -> None:
        if prompt_tokens is not None:
            self.measured_prompt_tokens = prompt_tokens
            self.measured_message_chars = AgentContextMixin._message_char_estimate(messages)

    def microcompact(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return AgentContextMixin._microcompact_messages(messages, max_chars=self.max_tool_chars)

    def estimate_tokens(self, messages: list[dict[str, Any]]) -> int:
        return AgentContextMixin._estimate_context_tokens(
            messages,
            measured_prompt_tokens=self.measured_prompt_tokens,
            measured_message_chars=self.measured_message_chars,
        )

    def compact_if_needed(
        self,
        messages: list[dict[str, Any]],
        *,
        summary_builder: Callable[[list[dict[str, Any]]], str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        compressed, did_compact, _, _ = AgentContextMixin._compress_messages_if_needed(
            messages,
            max_context_chars=self.max_context_chars,
            context_window_tokens=self.context_window_tokens,
            reserve_tokens=self.reserve_tokens,
            measured_prompt_tokens=self.measured_prompt_tokens,
            measured_message_chars=self.measured_message_chars,
            trigger_tokens=self.trigger_tokens,
            summary_builder=summary_builder,
            keep_recent=self.keep_recent,
        )
        if did_compact:
            self.compaction_count += 1
            self.measured_prompt_tokens = None
            self.measured_message_chars = None
        return compressed, did_compact
