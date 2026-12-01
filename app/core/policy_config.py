"""Agent 策略配置。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict


class PolicyConfig(BaseModel):
    # policy 作为独立配置对象，方便 baseline / improved 实验复现。
    model_config = ConfigDict(extra="forbid")

    policy_id: str
    description: str
    max_steps: int = 12
    max_retries: int = 2
    max_patch_files: int = 1
    agent_type: str = "rule_based"
    patch_strategy: str = "baseline"
    reflection_mode: Literal["rules", "evidence"] = "rules"
    harness_mode: Literal["strict", "weak"] = "strict"
    enable_proactive_verification: bool = False
    enable_proactive_verification_prompt: bool = False
    disable_auto_finalize: bool = False
    enable_autonomous_convergence: bool = False
    wall_clock_budget_sec: float | None = None
    llm_provider: str | None = None
    llm_max_output_tokens: int | None = None
    llm_max_context_chars: int | None = None
    llm_context_window_tokens: int | None = None
    llm_reserve_tokens: int | None = None
    llm_compaction_mode: str | None = None
    llm_compaction_trigger_tokens: int | None = None
    llm_compaction_max_output_tokens: int | None = None
    llm_timeout_sec: float | None = None
    llm_client_max_retries: int | None = None
    pytest_additional_flags: list[str] = []
    code_intelligence_backend: str = "none"
    codebase_memory_binary: str = "codebase-memory-mcp"
    codebase_memory_index_mode: str = "fast"
    codebase_memory_always_shadow_copy: bool = True
    code_intelligence_timeout_sec: float = 10.0
    code_intelligence_max_results: int = 8

    def to_dict(self) -> dict:
        return self.model_dump(mode="json")


DEFAULT_POLICY = PolicyConfig(
    policy_id="inline_default",
    description="默认内联策略配置。",
)


def load_policy_config(path: str | Path | None = None) -> PolicyConfig:
    # 不传 path 时使用默认配置；传入时从 JSON 读取，支持后续实验切换。
    if path is None:
        return DEFAULT_POLICY
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return PolicyConfig.model_validate(payload)
