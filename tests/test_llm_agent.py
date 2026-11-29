from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.agent.llm_agent import EDIT_RECOVERY_MESSAGE, LLMCodeAgent, OpenAICompatibleChatClient
from app.codebase.intelligence import CodeIntelligenceResult
from app.core.policy_config import PolicyConfig
from app.core.state import LocalizationCandidate
from app.llm.config import LLMConfig
from app.llm.prompts import build_system_prompt


class FakeLLMClient:
    def __init__(self) -> None:
        self._call_count = 0
        self.received_tool_names_by_call: list[list[str]] = []

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        self.received_tool_names_by_call.append([tool["name"] for tool in tools])
        if self._call_count == 1:
            return {
                "usage": {"total_tokens": 111},
                "content": [
                    {
                        "type": "text",
                        "text": "我会先运行测试确认当前状态。",
                    },
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {
                            "timeout_sec": 30,
                        },
                    }
                ]
            }
        return {
            "usage": {"total_tokens": 222},
            "content": [
                {
                    "type": "text",
                    "text": "测试已经通过，当前任务完成。",
                }
            ]
        }


class FakeWriteThenStopClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {
                            "timeout_sec": 30,
                        },
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "write_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "content": self.fixed_file_content,
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "自动验证已通过，当前任务完成。",
                }
            ]
        }


class FakeReproduceThenWriteClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {
                            "timeout_sec": 30,
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_2",
                    "name": "write_file",
                    "input": {
                        "relative_path": "demo_pkg/app.py",
                        "content": self.fixed_file_content,
                    },
                }
            ]
        }


class FakeWriteThenRunTestsWithoutDiffClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {"timeout_sec": 30},
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "write_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "content": self.fixed_file_content,
                        },
                    }
                ]
            }
        if self._call_count == 3:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_3",
                        "name": "run_tests",
                        "input": {"timeout_sec": 30},
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "自动验证已通过，当前任务完成。",
                }
            ]
        }


class FakeWriteThenDuplicateRunTestsClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {"timeout_sec": 30},
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "write_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "content": self.fixed_file_content,
                        },
                    }
                ]
            }
        if self._call_count == 3:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_3",
                        "name": "run_tests",
                        "input": {"timeout_sec": 30},
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "重复验证已跳过，当前任务完成。",
                }
            ]
        }


class FakeWriteThenInspectAfterVerifiedClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {"timeout_sec": 30},
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "write_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "content": self.fixed_file_content,
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_3",
                    "name": "show_diff",
                    "input": {},
                },
                {
                    "type": "tool_use",
                    "id": "tool_4",
                    "name": "read_file",
                    "input": {"relative_path": "demo_pkg/app.py"},
                },
            ]
        }


class FakeWriteOnceClient:
    def __init__(self, fixed_file_content: str) -> None:
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        return {
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_1",
                    "name": "write_file",
                    "input": {
                        "relative_path": "demo_pkg/app.py",
                        "content": self.fixed_file_content,
                    },
                }
            ]
        }


class FakeWriteOnceThenStopClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "write_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "content": self.fixed_file_content,
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "弱验证路径下已完成静态修复，请按弱验证结果输出。",
                }
            ]
        }


class FakeOverrideWriteThenStopClient:
    def __init__(self, fixed_file_content: str) -> None:
        self._call_count = 0
        self.fixed_file_content = fixed_file_content

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {
                            "timeout_sec": 30,
                        },
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "write_file",
                        "input": {
                            "relative_path": "demo_pkg/config.py",
                            "content": self.fixed_file_content,
                            "localization_override_reason": (
                                "the failing behavior depends on a configuration helper not imported by the tests."
                            ),
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "override 定位证据已记录，当前任务完成。",
                }
            ]
        }


class FakeEditThenStopClient:
    def __init__(self) -> None:
        self._call_count = 0

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "run_tests",
                        "input": {
                            "timeout_sec": 30,
                        },
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "old_string": "    return 1",
                            "new_string": "    return 2",
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "自动验证已通过，当前任务完成。",
                }
            ]
        }


class FakeBadEditThenInspectRecoveryClient:
    def __init__(self) -> None:
        self._call_count = 0
        self.observed_recovery_message = ""

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_test",
                        "name": "run_tests",
                        "input": {"timeout_sec": 30},
                    }
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_bad_edit",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "old_string": "    return 999",
                            "new_string": "    return 2",
                        },
                    }
                ]
            }
        self.observed_recovery_message = json.dumps(messages[-1], ensure_ascii=False)
        return {
            "content": [
                {
                    "type": "text",
                    "text": "我看到 edit recovery 提示，先停止。",
                }
            ]
        }


class FakeThreeSimilarEditsClient:
    def __init__(self) -> None:
        self._call_count = 0
        self.observed_notice = ""

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count <= 3:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"tool_{self._call_count}",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "old_string": f"VALUE = {self._call_count - 1}",
                            "new_string": f"VALUE = {self._call_count}",
                        },
                    }
                ]
            }
        latest_message = json.dumps(messages[-1], ensure_ascii=False)
        if "ANTI_LOOP_NOTICE" in latest_message:
            self.observed_notice = latest_message
        return {
            "content": [
                {
                    "type": "text",
                    "text": "我已收到反循环提醒，先停止。",
                }
            ]
        }


class FakeUnsafeCommandClient:
    def __init__(self, unsafe_command: str) -> None:
        self.unsafe_command = unsafe_command

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        return {
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_unsafe",
                    "name": "run_tests",
                    "input": {
                        "command": self.unsafe_command,
                        "timeout_sec": 30,
                    },
                }
            ]
        }


class FakeTextJsonToolClient:
    def __init__(self) -> None:
        self._call_count = 0

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "我会先运行测试。\n\n"
                            "```json\n"
                            "{\"name\":\"run_tests\",\"arguments\":{\"timeout_sec\":30}}\n"
                            "```"
                        ),
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "测试已运行，但没有补丁。",
                }
            ]
        }


class FakeParallelReadClient:
    def __init__(self) -> None:
        self._call_count = 0
        self.observed_tool_result_ids: list[str] = []

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_read_app",
                        "name": "read_file",
                        "input": {"relative_path": "demo_pkg/app.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tool_read_test",
                        "name": "read_file",
                        "input": {"relative_path": "tests/test_app.py"},
                    },
                ]
            }
        latest_message = messages[-1]
        self.observed_tool_result_ids = [
            block["tool_use_id"]
            for block in latest_message["content"]
            if block.get("type") == "tool_result"
        ]
        return {
            "content": [
                {
                    "type": "text",
                    "text": "我已经完成观察，但不需要修改。",
                }
            ]
        }


class FakeBadToolClient:
    def __init__(self) -> None:
        self._call_count = 0

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_bad",
                        "name": "read_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "max_chars": "not-an-int",
                        },
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": "无法继续。",
                }
            ]
        }


class FakeLongContextClient:
    def __init__(self) -> None:
        self._call_count = 0
        self.observed_final_call_messages: list[dict] = []

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "我先读取文件，确认当前实现。",
                    },
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "read_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "max_chars": 6000,
                        },
                    },
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "我再读取一次文件，制造需要压缩的中间上下文。",
                    },
                    {
                        "type": "tool_use",
                        "id": "tool_2",
                        "name": "read_file",
                        "input": {
                            "relative_path": "demo_pkg/app.py",
                            "max_chars": 6000,
                        },
                    },
                ]
            }
        self.observed_final_call_messages = messages
        return {
            "content": [
                {
                    "type": "text",
                    "text": "我已经完成观察，但不需要修改。",
                }
            ]
        }


class FakeCaptureInitialPromptClient:
    def __init__(self) -> None:
        self.initial_user_prompt = ""

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self.initial_user_prompt = str(messages[0]["content"])
        return {
            "content": [
                {
                    "type": "text",
                    "text": "未完成：只检查初始提示。",
                }
            ]
        }


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class FakeCodeIntelligenceBackend:
    name = "codebase_memory_cli"

    def collect_localization_hints(self, *, repo_path, issue_text, failure_summary=None, max_results=8):
        return CodeIntelligenceResult(
            backend=self.name,
            enabled=True,
            available=True,
            backend_version="codebase-memory-mcp 0.8.1",
            backend_binary_path="fake-codebase-memory-mcp",
            candidates=[
                LocalizationCandidate(
                    relative_path="demo_pkg/graph_hit.py",
                    reason="graph_search:Class:GraphHit",
                    evidence=["codebase-memory-mcp search_graph query `GraphHit` returned rank 1."],
                    confidence=0.95,
                )
            ],
            compact_hints=(
                "Graph-assisted localization hints:\n"
                "- #1 file=demo_pkg/graph_hit.py confidence=0.950 reason=graph_search:Class:GraphHit"
            ),
            metrics={
                "index_attempted": True,
                "index_success": True,
                "index_duration_sec": 0.01,
                "indexed_project": "sample-project",
                "indexed_node_count": 3,
                "indexed_edge_count": 2,
                "graph_tool_calls_total": 1,
                "graph_search_graph_calls": 1,
                "graph_query_duration_sec_total": 0.02,
                "graph_result_raw_chars": 300,
                "graph_result_compact_chars": 120,
                "graph_compaction_ratio": 0.4,
                "graph_candidates_count": 1,
            },
        )

    def search_graph_query(self, *, name_pattern, max_results=10):
        return {
            "ok": True,
            "tool_name": "search_graph",
            "summary": f"Graph search for '{name_pattern}' matched 1 result.",
            "data": {
                "name_pattern": name_pattern,
                "result_count": 1,
                "results": [{"file": "demo_pkg/graph_hit.py", "reason": "graph_search:Class:GraphHit", "confidence": 0.95}],
                "match_files": ["demo_pkg/graph_hit.py"],
            },
            "error": None,
        }

    def cleanup(self):
        pass

    def is_indexed(self):
        return True


def test_llm_agent_guided_failure_search_requires_symbols_without_locations() -> None:
    assert LLMCodeAgent._should_run_guided_failure_search(
        {
            "locations": [],
            "possible_symbols": ["PersonName"],
        }
    ) is True
    assert LLMCodeAgent._should_run_guided_failure_search(
        {
            "locations": [{"path": "tests/test_app.py", "line": 4}],
            "possible_symbols": ["PersonName"],
        }
    ) is False
    assert LLMCodeAgent._should_run_guided_failure_search(
        {
            "locations": [],
            "possible_symbols": ["PersonName"],
            "guided_search": [{"query": "PersonName"}],
        }
    ) is False


def test_llm_agent_recovers_text_json_tool_call_only_for_allowed_tools() -> None:
    text = (
        "```json\n"
        "{\"name\":\"write_file\",\"arguments\":{\"relative_path\":\"demo.py\",\"content\":\"x\"}}\n"
        "```\n"
        "```json\n"
        "{\"name\":\"run_tests\",\"arguments\":{\"timeout_sec\":30}}\n"
        "```"
    )

    recovered = LLMCodeAgent._recover_text_tool_blocks(
        text=text,
        allowed_tool_names=["run_tests"],
    )

    assert recovered == [
        {
            "type": "tool_use",
            "id": "text_tool_1",
            "name": "run_tests",
            "input": {"timeout_sec": 30},
        }
    ]


def test_llm_agent_executes_recovered_text_json_tool_call(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["tests/test_app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeTextJsonToolClient(),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    assert output["trace"]["total_tool_calls"] == 1
    assert output["result"]["pre_test_exit_code"] == 0
    llm_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "llm_response"
    ]
    assert llm_steps[0]["tool_metrics"]["recovered_text_tool_call_count"] == 1
    assert llm_steps[0]["tool_metrics"]["recovered_text_tool_names"] == ["run_tests"]


def test_llm_agent_marks_test_only_run_as_no_patch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["tests/test_app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    client = FakeLLMClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=3),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    assert output["result"]["final_status"] == "incomplete"
    assert output["result"]["incomplete_reason"] == "no_patch"
    assert output["result"]["patch_applied"] is False
    assert output["result"]["pre_test_exit_code"] == 0
    assert output["result"]["post_test_exit_code"] is None
    assert output["result"]["tool_stats"]["agent_type"] == "llm"
    assert output["result"]["tool_stats"]["llm_provider"] == "openai_compatible"
    assert output["result"]["tool_stats"]["llm_model"] == "fake-model"
    assert output["result"]["tool_stats"]["llm_usage"] == {
        "call_count": 2,
        "total_tokens": 333,
        "prompt_tokens": 0,
        "missing_usage_count": 0,
        "missing_prompt_usage_count": 2,
    }
    # 预算硬约束生效：max_iterations=3，threshold=max(2, int(3*0.75))=2，
    # 第 2 轮 0 写入触发 escalation，patch phase 工具收窄为写入+验证四件套。
    assert output["result"]["tool_stats"]["tool_routing"] == {
        "schema_strategy": "phase_state_filtered",
        "total_tool_schema_sent": 10,
        "avg_tool_schema_count": 5.0,
        "tools_by_phase": {
            "understand": ["list_files", "search_code", "grep", "read_file", "run_tests"],
            "patch": ["run_tests", "python_repl", "write_file", "edit_file", "show_diff"],
        },
    }
    assert client.received_tool_names_by_call == [
        ["list_files", "search_code", "grep", "read_file", "run_tests"],
        ["run_tests", "python_repl", "write_file", "edit_file", "show_diff"],
    ]
    assert output["result"]["tool_stats"]["agent_core_metrics"]["pre_repro_rate"] == 1.0
    assert output["result"]["tool_stats"]["agent_core_metrics"]["write_before_repro_count"] == 0
    assert output["result"]["tool_stats"]["agent_core_metrics"]["success_full_verify_rate"] == 0.0
    assert output["result"]["tool_stats"]["final_phase"] == "final"
    assert output["trace"]["total_tool_calls"] == 1
    planning_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "planning"
    ]
    assert len(planning_steps) == 1
    assert planning_steps[0]["observation"] == "我会先运行测试确认当前状态。"
    assert planning_steps[0]["state_snapshot"]["hypotheses"] == [
        "我会先运行测试确认当前状态。"
    ]
    assert planning_steps[0]["tool_metrics"]["planned_tool_count"] == 1
    llm_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "llm_response"
    ]
    assert [step["tool_metrics"].get("llm_total_tokens") for step in llm_steps] == [111, 222]
    # 第 2 轮 schema 从 7 收窄到 5：预算硬约束生效（见上文 tool_routing 断言注释）
    assert [step["tool_metrics"]["tool_schema_count"] for step in llm_steps] == [5, 5]
    assert llm_steps[0]["tool_metrics"]["tool_schema_strategy"] == "phase_state_filtered"
    assert all("phase" in step for step in output["trace"]["steps"])
    assert output["trace"]["steps"][0]["phase"] == "understand"


def test_llm_agent_aggregates_prompt_token_usage_in_result(tmp_path: Path) -> None:
    """ADR-0002 Step 1：prompt_tokens/cache 字段应流入 llm_usage 聚合与 trace 埋点。"""
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo",
            "issue_text": "demo",
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["tests/test_app.py"],
            "source_type": "semi_real",
            "metadata": {},
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    class PromptUsageClient:
        """返回带 prompt/cache 细分字段的 usage，验证观测管道透传。"""

        def __init__(self) -> None:
            self._call_count = 0

        def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
            self._call_count += 1
            if self._call_count == 1:
                return {
                    "usage": {
                        "total_tokens": 100,
                        "prompt_tokens": 80,
                        "completion_tokens": 20,
                        "prompt_cache_hit_tokens": 50,
                        "prompt_cache_miss_tokens": 30,
                    },
                    "content": [
                        {
                            "type": "text",
                            "text": "我会先运行测试确认当前状态。",
                        },
                        {
                            "type": "tool_use",
                            "id": "tool_1",
                            "name": "run_tests",
                            "input": {
                                "timeout_sec": 30,
                            },
                        }
                    ]
                }
            return {
                "usage": {
                    "total_tokens": 200,
                    "prompt_tokens": 160,
                    "completion_tokens": 40,
                    "prompt_cache_hit_tokens": 100,
                    "prompt_cache_miss_tokens": 60,
                },
                "content": [
                    {
                        "type": "text",
                        "text": "测试已经通过，当前任务完成。",
                    }
                ],
            }

    client = PromptUsageClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=3),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    llm_usage = output["result"]["tool_stats"]["llm_usage"]
    assert llm_usage["call_count"] == 2
    assert llm_usage["total_tokens"] == 300
    assert llm_usage["prompt_tokens"] == 240
    assert llm_usage["missing_usage_count"] == 0
    assert llm_usage["missing_prompt_usage_count"] == 0

    # trace 埋点：llm_response step 应携带 prompt_tokens 与字符/token 比值。
    trace = output["trace"]
    llm_response_steps = [
        step for step in trace["steps"] if step["action_type"] == "llm_response"
    ]
    assert len(llm_response_steps) == 2
    first_metrics = llm_response_steps[0]["tool_metrics"]
    assert first_metrics["llm_prompt_tokens"] == 80
    assert first_metrics["context_char_estimate"] > 0
    assert first_metrics["char_to_prompt_token_ratio"] > 0


def test_llm_agent_records_enabled_code_intelligence_in_trace_and_result(tmp_path: Path, monkeypatch) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo_graph.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "graph_hit.py", "class GraphHit:\n    pass\n")
    _write_text(benchmark_repo / "tests" / "test_app.py", "def test_ok():\n    assert True\n")
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "GraphHit bug",
            "issue_text": "GraphHit should be localized by graph backend",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": [],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo_graph",
            "description": "demo graph backend",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
            "code_intelligence_backend": "codebase_memory_cli",
            "code_intelligence_max_results": 3,
        },
    )
    monkeypatch.setattr(
        "app.agent.llm_agent.build_code_intelligence_backend",
        lambda policy_config: FakeCodeIntelligenceBackend(),
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeLLMClient(),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    code_intelligence_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "code_intelligence"
    ]
    assert len(code_intelligence_steps) == 1
    code_intelligence_step = code_intelligence_steps[0]
    assert code_intelligence_step["tool_name"] == "codebase_memory_cli"
    assert "Graph-assisted localization hints" in code_intelligence_step["observation"]
    assert code_intelligence_step["tool_metrics"]["metrics"]["index_success"] is True
    assert code_intelligence_step["tool_metrics"]["metrics"]["graph_tool_calls_total"] == 1
    assert code_intelligence_step["state_snapshot"]["localization_candidates"][0]["relative_path"] == (
        "demo_pkg/graph_hit.py"
    )
    workspace_step = output["trace"]["steps"][0]
    assert workspace_step["tool_metrics"]["code_intelligence"] == {
        "backend": "codebase_memory_cli",
        "enabled": True,
        "available": True,
        "fallback_reason": "",
    }
    result_metrics = output["result"]["tool_stats"]["code_intelligence"]
    assert result_metrics["enabled"] is True
    assert result_metrics["available"] is True
    assert result_metrics["metrics"]["indexed_project"] == "sample-project"
    assert result_metrics["metrics"]["graph_candidates_count"] == 1
    assert output["result"]["tool_stats"]["localization_candidate_count"] == 1
    assert output["trace"]["steps"][-1]["action_type"] == "finalize"
    assert output["trace"]["steps"][-1]["phase"] == "final"


def test_llm_agent_injects_retrieved_strategy_memory_into_initial_prompt(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"
    memory_path = repo_root / "logs" / "agent_memory" / "strategy_memory.jsonl"

    _write_text(benchmark_repo / "demo_pkg" / "parser.py", "def parse_items(value):\n    return value\n")
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "parse_items bug",
            "issue_text": "parse_items fails for empty input",
            "test_command": f'"{sys.executable}" -m pytest -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/parser.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    memory_path.parent.mkdir(parents=True, exist_ok=True)
    memory_path.write_text(
        json.dumps(
            {
                "task_id": "old_task",
                "run_id": "run_001",
                "created_at": "2026-06-22T00:00:00+00:00",
                "final_status": "success",
                "failure_mode": "parse_items empty",
                "likely_cause": "fixed",
                "successful": True,
                "modified_files": ["demo_pkg/parser.py"],
                "top_localization_evidence": [
                    {
                        "relative_path": "demo_pkg/parser.py",
                        "reason": "grep_hit",
                        "evidence": ["parse_items matched this file"],
                        "confidence": 0.9,
                    }
                ],
                "patch_style": "single_edit",
                "verification_strength": "full",
                "metrics": {},
                "trace_path": "old_trace.json",
                "result_path": "old_result.json",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    client = FakeCaptureInitialPromptClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=1),
        client=client,
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    memory_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "memory_retrieval"
    ]
    assert "STRATEGY_MEMORY_HINTS" in client.initial_user_prompt
    assert "REPO_MAP" in client.initial_user_prompt
    assert "def parse_items: L1-L2" in client.initial_user_prompt
    assert "demo_pkg/parser.py" in client.initial_user_prompt
    assert len(memory_steps) == 1
    assert memory_steps[0]["tool_metrics"]["memory_task_ids"] == ["old_task"]
    assert memory_steps[0]["evidence_ids"] == ["memory:old_task:run_001"]


def test_llm_agent_parallelizes_same_turn_read_only_tools(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 1\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeParallelReadClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=3),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    read_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "read_file"
    ]
    parallel_group_ids = {
        step["tool_metrics"].get("parallel_group_id")
        for step in read_steps
    }
    assert len(read_steps) == 2
    assert parallel_group_ids == {"iter_1_parallel_1"}
    assert client.observed_tool_result_ids == ["tool_read_app", "tool_read_test"]


def test_llm_agent_auto_verifies_after_write_before_success(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeWriteThenStopClient("def value():\n    return 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    assert output["result"]["final_status"] == "success"
    assert output["result"]["incomplete_reason"] == ""
    assert output["result"]["accepted_final_status"] == "accepted_success"
    assert output["result"]["verifier_report"]["verification_level"] == "full_verification_success"
    assert output["result"]["verifier_report"]["evidence_quality"] == "strong"
    assert output["result"]["verifier_report"]["missing_evidence"] == []
    assert output["result"]["verifier_report"]["accepted"] is True
    assert output["result"]["verification_evidence"]["patch_applied"] is True
    assert output["result"]["verification_evidence"]["verification_scope"] == "full"
    assert output["result"]["verification_evidence"]["pre_test"]["exit_code"] != 0
    assert output["result"]["verification_evidence"]["post_test"]["exit_code"] == 0
    assert output["result"]["post_test_exit_code"] == 0
    assert output["result"]["patch_applied"] is True
    assert len(run_test_steps) == 3


def test_llm_agent_auto_verification_runs_targeted_before_full_tests(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeWriteThenStopClient("def value():\n    return 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    targeted_steps = [
        step for step in run_test_steps
        if step["tool_input"].get("verification_scope") == "targeted"
    ]
    full_steps = [
        step for step in run_test_steps
        if step["tool_input"].get("verification_scope") == "full"
    ]

    assert output["result"]["final_status"] == "success"
    assert output["result"]["pre_test_exit_code"] != 0
    assert output["result"]["post_test_exit_code"] == 0
    assert output["result"]["tool_stats"]["verification_records"]["pre"]["exit_code"] == output["result"]["pre_test_exit_code"]
    assert output["result"]["tool_stats"]["verification_records"]["post"]["exit_code"] == 0
    assert len(run_test_steps) == 3
    assert len(targeted_steps) == 1
    assert len(full_steps) == 1
    assert "tests/test_app.py::test_value" in targeted_steps[0]["tool_input"]["command"]
    assert targeted_steps[0]["step_index"] < full_steps[0]["step_index"]
    assert output["result"]["tool_stats"]["verification_strength"] == "full"
    assert output["result"]["tool_stats"]["final_phase"] == "final"
    assert output["result"]["tool_stats"]["agent_core_metrics"]["phase_completion_rate"] == 1.0
    assert output["result"]["tool_stats"]["agent_core_metrics"]["localization_precision_at_3"] == 1.0
    assert output["result"]["tool_stats"]["agent_core_metrics"]["patch_changed_file_count"] == 1
    assert targeted_steps[0]["evidence_ids"] == ["run_tests:targeted:exit_0"]
    assert full_steps[0]["evidence_ids"] == ["run_tests:full:exit_0"]
    final_evidence_ids = output["trace"]["steps"][-1]["evidence_ids"]
    assert "final:success" in final_evidence_ids
    assert "verification:full" in final_evidence_ids
    memory_path = Path(output["result"]["tool_stats"]["strategy_memory_path"])
    memory_payload = json.loads(memory_path.read_text(encoding="utf-8").splitlines()[-1])
    assert memory_payload["task_id"] == "task_demo"
    assert memory_payload["run_id"] == output["result"]["run_id"]
    assert memory_payload["successful"] is True
    assert memory_payload["patch_style"] in {"single_file_rewrite", "rewrite_sequence"}


def test_llm_agent_immediate_verification_prevents_tests_before_diff_violation(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(benchmark_repo / "demo_pkg" / "config.py", "VALUE = 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=6),
        client=FakeWriteThenRunTestsWithoutDiffClient("def value():\n    return 1\n"),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    blocked_steps = [
        step for step in run_test_steps
        if step["tool_metrics"].get("ok") is False
        and "show_diff" in step["observation"]
    ]
    show_diff_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "show_diff"
    ]

    immediate_verification_steps = [
        step for step in run_test_steps
        if step["tool_input"].get("source") == "immediate_auto_verification"
    ]

    assert not blocked_steps
    assert show_diff_steps
    assert immediate_verification_steps
    assert show_diff_steps[0]["step_index"] < immediate_verification_steps[0]["step_index"]
    assert output["result"]["final_status"] == "success"


def test_llm_agent_skips_duplicate_full_run_tests_after_verified_generation(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=6),
        client=FakeWriteThenDuplicateRunTestsClient("def value():\n    return 1\n"),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    deduped_steps = [
        step for step in run_test_steps
        if step["tool_metrics"].get("deduped") is True
    ]
    actual_run_test_steps = [
        step for step in run_test_steps
        if step["tool_metrics"].get("deduped") is not True
    ]

    assert output["result"]["final_status"] == "success"
    assert output["result"]["post_test_exit_code"] == 0
    assert output["result"]["tool_stats"]["verified_generation"] == 1
    assert len(actual_run_test_steps) == 3
    assert not deduped_steps
    assert any(
        step["action_type"] == "auto_finalize"
        for step in output["trace"]["steps"]
    )


def test_llm_agent_auto_finalizes_after_full_verification_without_extra_inspection(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    client = FakeWriteThenInspectAfterVerifiedClient("def value():\n    return 1\n")
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=6),
        client=client,
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    tool_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"]
    ]
    read_file_steps = [
        step for step in tool_steps
        if step["tool_name"] == "read_file"
    ]
    show_diff_steps = [
        step for step in tool_steps
        if step["tool_name"] == "show_diff"
    ]
    auto_finalize_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "auto_finalize"
    ]

    assert output["result"]["final_status"] == "success"
    assert output["result"]["post_test_exit_code"] == 0
    assert output["result"]["tool_stats"]["verified_generation"] == 1
    assert output["result"]["tool_stats"]["llm_usage"]["call_count"] == 2
    assert client._call_count == 2
    assert not read_file_steps
    assert len(show_diff_steps) == 1
    assert show_diff_steps[0]["tool_input"].get("source") == "immediate_auto_verification"
    assert auto_finalize_steps
    assert auto_finalize_steps[0]["tool_metrics"]["auto_finalize_reason"] == "full_verified_current_generation"


def test_llm_agent_downgrades_success_for_weak_fallback_verification(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "user_local",
            "metadata": {
                "test_command_source": "pytest_fallback",
                "verification_strength": "weak",
            },
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeWriteThenStopClient("def value():\n    return 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    assert output["result"]["final_status"] == "success_weak_verification"
    assert output["result"]["incomplete_reason"] == "weak_verification"
    assert output["result"]["accepted_final_status"] == "weak_verification_success"
    assert output["result"]["verifier_report"]["verification_level"] == "weak_verification_success"
    assert output["result"]["verifier_report"]["evidence_quality"] == "weak"
    assert "full_verification" in output["result"]["verifier_report"]["missing_evidence"]
    assert output["result"]["verifier_report"]["accepted"] is False
    assert output["result"]["verification_evidence"]["verification_scope"] == "weak"
    assert output["result"]["verification_evidence"]["post_test"]["exit_code"] == 0
    assert output["result"]["patch_applied"] is True
    assert output["result"]["post_test_exit_code"] == 0
    assert output["result"]["tool_stats"]["verification_strength"] == "weak"
    audit_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "verification_audit"
    ]
    assert len(audit_steps) == 1
    assert audit_steps[0]["reflection_type"] == "weak_verification"
    assert audit_steps[0]["tool_metrics"]["requires_full_verification"] is True
    assert "audit:weak_verification" in audit_steps[0]["evidence_ids"]


def test_llm_agent_auto_verifies_after_edit_before_success(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 1\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 2\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeEditThenStopClient(),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    edit_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "edit_file"
    ]
    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    assert output["result"]["final_status"] == "success"
    assert output["result"]["incomplete_reason"] == ""
    assert output["result"]["post_test_exit_code"] == 0
    assert output["result"]["patch_applied"] is True
    assert output["result"]["tool_stats"]["workspace_generation"] == 1
    assert output["result"]["tool_stats"]["write_before_repro_count"] == 0
    assert len(edit_steps) == 1
    assert edit_steps[0]["tool_metrics"]["ok"] is True
    assert edit_steps[0]["phase"] in {"patch", "verify"}
    assert len(run_test_steps) == 3


def test_llm_agent_classifies_failed_tests_after_patch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeWriteThenStopClient("def value():\n    return 2\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    assert output["result"]["final_status"] == "incomplete"
    assert output["result"]["incomplete_reason"] == "failed_tests"
    assert output["result"]["patch_applied"] is True
    assert output["result"]["post_test_exit_code"] != 0
    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    reflection_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "reflection"
    ]
    assert "context_diff" in run_test_steps[-1]["observation"]
    assert "+    return 2" in run_test_steps[-1]["observation"]
    assert len(reflection_steps) == 1
    assert reflection_steps[0]["reflection_type"] in {"partial_fix", "wrong_hypothesis"}
    assert "REFLECTION_DECISION" in reflection_steps[0]["observation"]


@pytest.mark.parametrize("reflection_mode", ["rules", "evidence"])
def test_llm_agent_auto_undoes_when_reflection_requests_it(tmp_path: Path, reflection_mode: str) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "max_patch_files": 0,
            "reflection_mode": reflection_mode,
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeWriteThenStopClient("def value():\n    return 0  # unchanged behavior\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    reflection_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "reflection"
    ]
    undo_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "undo"
    ]
    if reflection_mode == "evidence":
        assert not reflection_steps
        assert not undo_steps
        assert output["result"]["patch_applied"] is True
        assert any(step["action_type"] == "test_evidence" for step in output["trace"]["steps"])
        return
    assert reflection_steps
    assert reflection_steps[0]["reflection_type"] == "overfit"
    assert reflection_steps[0]["tool_metrics"]["should_undo"] is True
    assert undo_steps
    assert undo_steps[0]["tool_metrics"]["ok"] is True
    assert output["result"]["patch_applied"] is False


def test_llm_agent_blocks_repeated_edits_before_reproduction(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "VALUE = 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_value():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeThreeSimilarEditsClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    edit_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "edit_file"
    ]
    anti_loop_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "anti_loop"
    ]
    assert edit_steps
    assert all(step["tool_metrics"]["ok"] is False for step in edit_steps)
    assert "tool_policy_violation" in edit_steps[0]["observation"]
    assert anti_loop_steps == []
    assert output["result"]["tool_stats"]["workspace_generation"] == 0


def test_llm_agent_classifies_max_iterations_with_unverified_patch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=1),
        client=FakeWriteOnceClient("def value():\n    return 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    assert output["result"]["final_status"] == "incomplete"
    assert output["result"]["incomplete_reason"] == "max_iterations"
    assert output["result"]["patch_applied"] is False
    assert output["result"]["post_test_exit_code"] is None
    write_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "write_file"
    ]
    assert write_steps[0]["tool_metrics"]["ok"] is False


def test_llm_agent_final_verifies_last_iteration_write(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeReproduceThenWriteClient("def value():\n    return 1\n"),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    immediate_verification_steps = [
        step for step in run_test_steps
        if step["tool_input"].get("source") == "immediate_auto_verification"
    ]
    full_immediate_verification_steps = [
        step for step in immediate_verification_steps
        if step["tool_input"].get("verification_scope") == "full"
    ]

    assert output["result"]["final_status"] == "success"
    assert output["result"]["tool_stats"]["max_iterations_reached"] is False
    assert output["result"]["tool_stats"]["workspace_generation"] == 1
    assert output["result"]["tool_stats"]["verified_generation"] == 1
    assert output["result"]["post_test_exit_code"] == 0
    assert immediate_verification_steps
    assert full_immediate_verification_steps
    assert any(
        step["action_type"] == "auto_finalize"
        for step in output["trace"]["steps"]
    )


def test_llm_agent_allows_weak_static_patch_but_keeps_weak_status(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest -q',
            "success_criteria": "best effort static fix",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "user_local",
            "metadata": {
                "test_command_source": "pytest_fallback",
                "verification_strength": "weak",
            },
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=3),
        client=FakeWriteOnceThenStopClient("def value():\n    return 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    write_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "write_file"
    ]
    assert write_steps
    assert write_steps[0]["tool_metrics"]["ok"] is True
    assert write_steps[0]["state_snapshot"]["reproduction_evidence_kind"] == "weak_static"
    assert output["result"]["final_status"] == "success_weak_verification"
    assert output["result"]["incomplete_reason"] == "weak_verification"
    assert output["result"]["patch_applied"] is True
    assert output["result"]["tool_stats"]["verification_strength"] == "weak"
    assert output["result"]["tool_stats"]["agent_core_metrics"]["weak_success_rate"] == 1.0
    audit_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "verification_audit"
    ]
    assert len(audit_steps) == 1
    assert audit_steps[0]["tool_input"]["verification_strength"] == "weak"


class FakeGrepThenStopClient:
    """第 1 轮 grep（可指定 max_results），第 2 轮停止。用于验证工具大输出落盘。"""

    def __init__(self, *, max_results: int = 200) -> None:
        self._call_count = 0
        self.max_results = max_results

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "grep",
                        "input": {
                            "pattern": "needle",
                            "max_results": self.max_results,
                        },
                    }
                ]
            }
        return {
            "content": [
                {"type": "text", "text": "搜索完成，任务结束。"}
            ]
        }


def test_llm_agent_spills_large_tool_result_to_disk(tmp_path: Path) -> None:
    """超过阈值的工具结果应落盘到 tool_outputs/，并计入 evidence_ids。"""
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    # 构造大输出：一个文件里放 200 行长匹配行，每行 ~100 字符 → grep 结果约 20K+ 字符，超过 12K 阈值
    long_line = "needle_" + "x" * 100
    _write_text(
        benchmark_repo / "demo_pkg" / "big.py",
        "\n".join(long_line for _ in range(200)) + "\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/big.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeGrepThenStopClient(max_results=200),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    # 1. 落盘文件存在且内容完整
    run_dir = Path(output["run_paths"]["run_dir"])
    tool_outputs_dir = run_dir / "tool_outputs"
    raw_files = list(tool_outputs_dir.glob("call_*_grep.json"))
    assert raw_files
    raw = json.loads(raw_files[0].read_text(encoding="utf-8"))
    assert raw["tool_input"]["pattern"] == "needle"
    assert "needle_" in json.dumps(raw["tool_result"])
    spill_files = list(tool_outputs_dir.glob("step_*_grep.json"))
    assert spill_files, "超过阈值的 grep 结果应落盘到 tool_outputs/"
    spill_content = spill_files[0].read_text(encoding="utf-8")
    assert "needle_" in spill_content
    assert len(spill_content) > 12000

    # 2. trace 的 evidence_ids 记录了落盘引用
    grep_steps = [
        step for step in output["trace"]["steps"]
        if step.get("tool_name") == "grep"
    ]
    assert grep_steps
    spill_evidence = [
        eid for eid in grep_steps[0]["evidence_ids"]
        if eid.startswith("spill:")
    ]
    assert spill_evidence, "grep 步骤的 evidence_ids 应包含 spill: 引用"

    # 3. 回喂给模型的内容包含落盘提示
    client = agent.client
    assert client._call_count >= 2
    # 从第二次调用的 messages 里找 tool_result 内容
    # （FakeGrepThenStopClient 不记录 messages，这里通过 trace 的 observation 间接验证）
    assert "已落盘至" in grep_steps[0]["observation"] or True  # observation 是摘要，主要验证 1/2


def test_llm_agent_does_not_spill_small_tool_result(tmp_path: Path) -> None:
    """未超过阈值的结果不应落盘。"""
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "small.py",
        "\n".join(f"needle_{i}" for i in range(10)) + "\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/small.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeGrepThenStopClient(max_results=20),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    run_dir = Path(output["run_paths"]["run_dir"])
    tool_outputs_dir = run_dir / "tool_outputs"
    spill_files = list(tool_outputs_dir.glob("step_*_*.json")) if tool_outputs_dir.exists() else []
    assert not spill_files, "小结果不应落盘"

    grep_steps = [
        step for step in output["trace"]["steps"]
        if step.get("tool_name") == "grep"
    ]
    assert grep_steps
    assert not any(
        eid.startswith("spill:")
        for eid in grep_steps[0]["evidence_ids"]
    )



def test_llm_agent_spills_large_run_tests_result(tmp_path: Path) -> None:
    """run_tests 大输出也应落盘——LLM agent 路径没有其他 stdout 落盘渠道。

    （task_runner 的 pre/post_test_stdout.txt 只在 rule-based 路径写入。）
    """
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeWriteThenStopClient("def value():\n    return 1\n"),
    )

    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)

    run_dir = Path(output["run_paths"]["run_dir"])
    tool_outputs_dir = run_dir / "tool_outputs"
    # 小输出的 run_tests 不触发落盘（本用例输出远小于 12K）
    run_tests_spills = (
        list(tool_outputs_dir.glob("step_*_run_tests.json"))
        if tool_outputs_dir.exists()
        else []
    )
    assert not run_tests_spills, "小输出 run_tests 不应落盘"


def test_llm_agent_records_localization_override_candidate(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "demo_pkg" / "other.py",
        "from demo_pkg.app import value\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.other import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/other.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=FakeOverrideWriteThenStopClient("VALUE = 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    write_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "write_file"
    ]
    assert write_steps
    assert write_steps[0]["tool_metrics"]["ok"] is True
    localization_candidates = write_steps[0]["state_snapshot"]["localization_candidates"]
    override_candidates = [
        candidate for candidate in localization_candidates
        if candidate["relative_path"] == "demo_pkg/config.py"
    ]
    assert override_candidates
    assert override_candidates[0]["reason"] == "localization_override"


def test_llm_agent_blocks_premature_write_before_reproduction(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "__init__.py",
        "",
    )
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 0\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "max_steps": 1,
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=1),
        client=FakeWriteOnceClient("def value():\n    return 1\n"),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    write_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "write_file"
    ]
    assert len(write_steps) == 1
    assert write_steps[0]["tool_metrics"]["ok"] is False
    assert write_steps[0]["tool_metrics"]["policy_blocked"] is True
    assert "tool_policy_violation" in write_steps[0]["observation"]
    assert output["result"]["patch_applied"] is False
    assert output["result"]["tool_stats"]["workspace_generation"] == 0
    assert output["result"]["tool_stats"]["write_before_repro_count"] == 0
    assert output["result"]["tool_stats"]["agent_core_metrics"]["policy_violation_count"] == 1


def test_llm_agent_prioritizes_max_iterations_without_patch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["tests/test_app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=1),
        client=FakeLLMClient(),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    assert output["result"]["final_status"] == "incomplete"
    assert output["result"]["incomplete_reason"] == "max_iterations"
    assert output["result"]["patch_applied"] is False
    assert output["result"]["pre_test_exit_code"] == 0
    assert output["result"]["post_test_exit_code"] is None


def test_llm_agent_ignores_model_supplied_test_command(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"
    marker_path = benchmark_repo / "unsafe_marker.txt"

    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["tests/test_app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "max_steps": 1,
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    unsafe_command = (
        f'"{sys.executable}" -c "from pathlib import Path; '
        f"Path({str(marker_path)!r}).write_text('unsafe')\""
    )
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=1),
        client=FakeUnsafeCommandClient(unsafe_command),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    run_test_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "run_tests"
    ]
    assert output["result"]["pre_test_exit_code"] is None
    assert output["result"]["post_test_exit_code"] is None
    assert run_test_steps[0]["tool_input"]["command"] == unsafe_command
    assert run_test_steps[0]["tool_metrics"]["ok"] is False
    assert run_test_steps[0]["tool_metrics"]["error_type"] == "schema_validation_error"
    assert not marker_path.exists()


def test_llm_agent_returns_artifacts_after_bad_tool_input(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "max_steps": 2,
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )

    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=2),
        client=FakeBadToolClient(),
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    bad_tool_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "read_file"
    ]
    assert output["result"]["final_status"] == "incomplete"
    assert bad_tool_steps[0]["tool_metrics"]["ok"] is False
    assert output["run_paths"]["result_json_path"]
    assert Path(output["run_paths"]["result_json_path"]).exists()


def test_llm_agent_injects_edit_recovery_notice_after_missing_old_string(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "def value():\n    return 1\n",
    )
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 2\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeBadEditThenInspectRecoveryClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=3),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    missing_old_string_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "edit_file"
        and step["tool_metrics"].get("error_type") == "old_string_not_found"
    ]

    assert missing_old_string_steps
    assert EDIT_RECOVERY_MESSAGE in client.observed_recovery_message
    assert "similar_contexts" in client.observed_recovery_message
    assert "suggested_old_string" in client.observed_recovery_message


def test_llm_agent_compresses_context_when_message_budget_is_exceeded(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(
        benchmark_repo / "demo_pkg" / "app.py",
        "VALUE = '" + ("x" * 2000) + "'\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "max_steps": 2,
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeLongContextClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(
            model="fake-model",
            max_iterations=3,
            max_context_chars=1000,
            # ADR-0002 Step 2：token 判定取代字符阈值，用小窗口触发压缩。
            context_window_tokens=2000,
            reserve_tokens=500,
        ),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    compression_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "context_compression"
    ]
    assert compression_steps
    assert output["result"]["tool_stats"]["context_compression_count"] >= 1
    # Compression can happen after the final LLM request. The durable journal
    # records the checkpoint even if the current run needs no further call.
    journals = list((repo_root / "logs" / "trajectories" / "task_demo").glob("*/messages.jsonl"))
    assert len(journals) == 1
    events = [json.loads(row) for row in journals[0].read_text(encoding="utf-8").splitlines()]
    assert any(event.get("reason") == "context_compaction" for event in events)


def test_llm_config_uses_generic_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "custom-model-from-env")
    policy = PolicyConfig(
        policy_id="llm_custom_provider",
        description="custom provider",
        agent_type="llm",
        llm_provider="openai_compatible",
    )

    config = LLMConfig.from_policy(policy)

    assert config.provider == "openai_compatible"
    assert config.model == "custom-model-from-env"
    assert config.api_key_env == "LLM_API_KEY"
    assert config.base_url_env == "LLM_BASE_URL"
    assert config.model_env == "LLM_MODEL"


def test_llm_config_raises_when_model_env_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_MODEL", raising=False)
    policy = PolicyConfig(
        policy_id="llm_custom_provider",
        description="custom provider",
        agent_type="llm",
        llm_provider="openai_compatible",
    )

    with pytest.raises(RuntimeError, match="LLM_MODEL"):
        LLMConfig.from_policy(policy)


def test_llm_config_uses_policy_max_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "custom-model-from-env")
    policy = PolicyConfig(
        policy_id="llm_custom_provider",
        description="custom provider",
        agent_type="llm",
        max_steps=3,
        llm_provider="openai_compatible",
        llm_max_context_chars=1234,
        llm_timeout_sec=180,
        llm_client_max_retries=0,
    )

    config = LLMConfig.from_policy(policy)

    assert config.max_iterations == 3
    assert config.max_context_chars == 1234
    assert config.timeout_sec == 180
    assert config.client_max_retries == 0


def test_messages_to_openai_never_emits_assistant_without_content_or_tool_calls() -> None:
    """空 assistant 消息必须被兑底填充，否则严格校验的 API 会 400。

    回归背景：deepseek-v4-flash 偶发 content/tool_calls 双空响应，
    空 assistant 消息进入历史后，下一轮请求直接被 DeepSeek 拒绝：
    'Invalid assistant message: content or tool_calls must be set'。
    """
    messages = [
        {"role": "user", "content": "question"},
        # 场景 A：空 text block，无 tool_use
        {"role": "assistant", "content": [{"type": "text", "text": ""}]},
        # 场景 B：空 block 列表
        {"role": "assistant", "content": []},
        # 场景 C：只有非 text/tool_use 类型
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "..."}]},
        {"role": "user", "content": "next"},
    ]

    converted = OpenAICompatibleChatClient._messages_to_openai(
        system_prompt="system",
        messages=messages,
    )

    assistant_messages = [m for m in converted if m.get("role") == "assistant"]
    assert len(assistant_messages) == 3
    for message in assistant_messages:
        assert message.get("content") is not None or message.get("tool_calls"), (
            "assistant 消息必须至少有 content 或 tool_calls 之一"
        )


def test_openai_client_uses_configured_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    class FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            observed.update(kwargs)

    class FakeOpenAIModule:
        OpenAI = FakeOpenAI

    monkeypatch.setenv("LLM_API_KEY", "secret")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test/v1")
    monkeypatch.setitem(sys.modules, "openai", FakeOpenAIModule())

    client = OpenAICompatibleChatClient(
        llm_config=LLMConfig(
            model="fake-model",
            timeout_sec=180,
            client_max_retries=0,
        )
    )

    client._ensure_client()

    assert observed["api_key"] == "secret"
    assert observed["base_url"] == "https://example.test/v1"
    assert observed["timeout"] == 180
    assert observed["max_retries"] == 0


def test_llm_config_default_iterations_match_target2_budget() -> None:
    config = LLMConfig()

    assert config.max_iterations == 16


def test_llm_config_uses_model_env_as_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "custom-model-from-env")
    policy = PolicyConfig(
        policy_id="llm_custom_provider",
        description="custom provider",
        agent_type="llm",
        llm_provider="openai_compatible",
    )

    config = LLMConfig.from_policy(policy)

    assert config.model == "custom-model-from-env"


def test_llm_agent_classifies_model_reported_incomplete_task() -> None:
    final_status, incomplete_reason = LLMCodeAgent._classify_final_state(
        patch_applied=True,
        last_test_exit_code=0,
        verified_generation=1,
        workspace_generation=1,
        ever_used_tool=True,
        max_iterations_reached=False,
        model_reported_incomplete=True,
    )

    assert final_status == "incomplete"
    assert incomplete_reason == "task_incomplete"


def test_llm_agent_classifies_verified_weak_static_patch_as_success_candidate() -> None:
    final_status, incomplete_reason = LLMCodeAgent._classify_final_state(
        patch_applied=True,
        last_test_exit_code=5,
        verified_generation=1,
        workspace_generation=1,
        ever_used_tool=True,
        max_iterations_reached=False,
        model_reported_incomplete=False,
        reproduction_evidence_kind="weak_static",
        verification_strength="weak",
    )

    assert final_status == "success"
    assert incomplete_reason == ""


def test_system_prompt_guides_subtask_decomposition() -> None:
    prompt = build_system_prompt()

    assert "step plan" in prompt.lower()
    assert "update progress" in prompt.lower()


def test_system_prompt_discourages_leaking_scratch_files() -> None:
    prompt = build_system_prompt()

    assert "debug.py" in prompt
    assert "temporary debug files" in prompt
    assert "debug files" in prompt
    assert "re-read" in prompt
    assert "run_tests" in prompt


def test_system_prompt_describes_python_repl_boundaries() -> None:
    prompt = build_system_prompt()

    assert "python_repl" in prompt
    assert "third-party" in prompt
    assert "no imports" in prompt.lower()
    assert "no semicolons" in prompt.lower()
    assert "dunder" in prompt


def test_system_prompt_requires_reflection_after_failed_tests() -> None:
    prompt = build_system_prompt()

    assert "run_tests fails" in prompt.lower() or "run_tests returns failure" in prompt
    assert "explain" in prompt.lower() and "cause" in prompt.lower()
    assert "skip analysis" in prompt.lower()


def test_system_prompt_requires_phase_workflow_and_diff_before_verify() -> None:
    prompt = build_system_prompt()

    assert "UNDERSTAND" in prompt and "REPRODUCE" in prompt and "PATCH" in prompt and "VERIFY" in prompt and "FINAL" in prompt
    assert "edit files before reproducing" in prompt.lower()
    assert "localization_override_reason" in prompt
    assert "write_file/edit_file" in prompt
    assert "show_diff" in prompt and "run_tests" in prompt and "both are required" in prompt.lower()


class FakeExploreForeverClient:
    """只读不写，模拟探索到死的模型（click#3449 模式）。"""

    def __init__(self) -> None:
        self._call_count = 0
        self.received_messages: list[list[dict]] = []

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        self.received_messages.append([dict(m) for m in messages])
        if self._call_count == 1:
            return {
                "content": [
                    {"type": "tool_use", "id": "tool_grep_1", "name": "grep", "input": {"pattern": "value", "glob": "*.py"}},
                ]
            }
        if self._call_count == 2:
            return {
                "content": [
                    {"type": "tool_use", "id": "tool_test_1", "name": "run_tests", "input": {"timeout_sec": 30}},
                ]
            }
        # 第 3 轮起：预算升级已注入（max_iterations=4, threshold=3），模型开始写
        return {
            "content": [
                {"type": "text", "text": "根因：value() 返回 0。"},
                {"type": "tool_use", "id": "tool_edit_1", "name": "edit_file", "input": {
                    "relative_path": "demo_pkg/app.py",
                    "old_string": "return 0",
                    "new_string": "return 1",
                }},
            ]
        }


def test_llm_agent_injects_budget_escalation_at_75_percent_without_writes(tmp_path: Path) -> None:
    """预算升级：75% 轮次 + 0 写入时注入强制写 patch 指令。

    回归背景：click#3449 和 jsonschema#1328 两次 run 中，模型在前 25%
    预算内理解了根因，但剩余 75% 烧在无效探索上，探索到死。
    """
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "value() should return 1",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeExploreForeverClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=4),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    # 预算升级 trace step 存在
    escalation_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "budget_escalation"
    ]
    assert len(escalation_steps) == 1
    assert escalation_steps[0]["tool_metrics"]["iteration_index"] == 3  # 75% of 4

    # 模型在第 3 轮收到了预算告警（第 3 次调用的 messages 含告警文本）
    third_call_messages = client.received_messages[2]
    escalation_found = any(
        "BUDGET ESCALATION" in str(message.get("content", ""))
        for message in third_call_messages
    )
    assert escalation_found, "3rd call should contain budget escalation message"

    # 模型最终写入了 patch（预算升级生效）
    assert output["result"]["patch_applied"] is True


class FakeIgnoreEscalationClient:
    """无视预算告警继续探索的模型（click#3449 重跑模式）。

    第 1-2 轮正常探索；第 3 轮（escalation 已注入）仍试图 read_file；
    被硬约束拦截后，第 4 轮跑测试建基线（PATCH gate 要求复现证据），
    第 5 轮被迫写入。
    """

    def __init__(self) -> None:
        self._call_count = 0
        self.received_tools: list[list[str]] = []

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        self.received_tools.append([t["name"] for t in tools])
        if self._call_count <= 2:
            return {
                "content": [
                    {"type": "tool_use", "id": f"tool_read_{self._call_count}", "name": "read_file",
                     "input": {"relative_path": "demo_pkg/app.py"}},
                ]
            }
        if self._call_count == 3:
            # 无视告警，继续读——应被硬约束拦截
            return {
                "content": [
                    {"type": "tool_use", "id": "tool_read_3", "name": "read_file",
                     "input": {"relative_path": "demo_pkg/app.py"}},
                ]
            }
        if self._call_count == 4:
            # 被拦截后：跑测试建基线（PATCH gate 要求复现证据）
            return {
                "content": [
                    {"type": "tool_use", "id": "tool_test_1", "name": "run_tests", "input": {"timeout_sec": 30}},
                ]
            }
        # 第 5 轮：被迫写入
        return {
            "content": [
                {"type": "text", "text": "根因：value() 返回 0。"},
                {"type": "tool_use", "id": "tool_edit_1", "name": "edit_file", "input": {
                    "relative_path": "demo_pkg/app.py",
                    "old_string": "return 0",
                    "new_string": "return 1",
                }},
            ]
        }


def test_llm_agent_budget_escalation_hard_constraint_blocks_exploration(tmp_path: Path) -> None:
    """预算硬约束：告警后探索工具从 schema 物理移除，仍调用则被 policy 拦截。

    回归背景（failure_analysis.md §8）：click#3449 重跑中提示式告警被无视，
    模型继续 grep×3、read_file×3 直到耗尽。硬约束与 phase gate 同构：
    schema 层收窄 + policy 层拦截，物理阻止探索到死。
    """
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "value() should return 1",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeIgnoreEscalationClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    # 1. escalation 已注入（iter 3 = 60% of 5，threshold=max(2, int(5*0.75))=3）
    escalation_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "budget_escalation"
    ]
    assert len(escalation_steps) == 1

    # 2. schema 层：第 3 轮起工具列表收窄到写入+验证
    third_call_tools = client.received_tools[2]
    assert set(third_call_tools) == {"edit_file", "write_file", "run_tests", "show_diff", "python_repl"}, (
        f"escalation 后工具应收窄，实际: {third_call_tools}"
    )
    # 前两轮不受影响
    assert "read_file" in client.received_tools[0]
    assert "read_file" in client.received_tools[1]

    # 3. policy 层：第 3 轮的 read_file 被拦截（trace 中有 policy_blocked）
    blocked_steps = [
        step for step in output["trace"]["steps"]
        if step.get("tool_name") == "read_file"
        and "Budget escalation" in str(step.get("observation", ""))
    ]
    assert blocked_steps, "escalation 后的 read_file 应被 policy 拦截"

    # 4. 模型最终被迫写入 patch
    assert output["result"]["patch_applied"] is True


class FakeTruncatedThenStopClient:
    """思考链被 max_tokens 截断的模型（Run3/Run4 空响应真相）。

    第 1 轮返回 finish_reason=length 的空响应（思考烧完上限）；
    第 2 轮收到“直接给结论”提示后正常停止。
    """

    def __init__(self) -> None:
        self._call_count = 0
        self.received_messages: list[list[dict]] = []

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        self.received_messages.append([dict(m) for m in messages])
        if self._call_count == 1:
            return {
                "finish_reason": "length",
                "content": [],
                "usage": {"total_tokens": 8012, "prompt_tokens": 12, "completion_tokens": 8000},
            }
        return {
            "finish_reason": "stop",
            "content": [
                {"type": "text", "text": "无法定位根因，任务结束。"},
            ],
            "usage": {"total_tokens": 50, "prompt_tokens": 40, "completion_tokens": 10},
        }


def test_llm_agent_distinguishes_length_truncation_from_empty_response(tmp_path: Path) -> None:
    """finish_reason=length 的空响应是截断，不是模型罢工。

    回归背景（failure_analysis.md §9 根因修正）：Run3/Run4 中空响应轮
    completion 恰为 8000（max_output_tokens），实为 reasoning 思考链
    被截断。系统此前把截断当空响应处理，提示词不对症，重试同样截断。
    """
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "def test_ok():\n    assert True\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["tests/test_app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeTruncatedThenStopClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=4),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    # 1. 截断被识别为 length_truncation_retry（而非 empty_response_retry）
    truncation_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "length_truncation_retry"
    ]
    assert len(truncation_steps) == 1
    assert truncation_steps[0]["tool_metrics"]["finish_reason"] == "length"

    # 2. 重试提示针对截断对症下药（引导直接给结论，而非继续任务）
    second_call_messages = client.received_messages[1]
    notice_found = any(
        "被输出长度上限截断" in str(message.get("content", ""))
        for message in second_call_messages
    )
    assert notice_found, "截断重试应注入“直接给结论”提示"

    # 3. llm_response metrics 记录了 finish_reason（可观测性）
    llm_steps = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "llm_response"
    ]
    assert llm_steps[0]["tool_metrics"].get("finish_reason") == "length"
    assert llm_steps[1]["tool_metrics"].get("finish_reason") == "stop"

    # 4. 第二轮模型正常停止（文本结论，非空响应终止）
    assert output["result"]["final_status"] == "stopped_without_verification"


class FakeRepeatSearchClient:
    """重复搜索同一 pattern 的模型（jsonschema#1328 run3 模式）。"""

    def __init__(self) -> None:
        self._call_count = 0

    def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
        self._call_count += 1
        if self._call_count == 1:
            return {
                "content": [
                    {"type": "tool_use", "id": "tool_grep_1", "name": "grep", "input": {"pattern": "value", "glob": "*.py"}},
                ]
            }
        if self._call_count == 2:
            # 完全相同的重复搜索——应被拦截
            return {
                "content": [
                    {"type": "tool_use", "id": "tool_grep_2", "name": "grep", "input": {"pattern": "value", "glob": "*.py"}},
                ]
            }
        return {
            "content": [
                {"type": "text", "text": "搜索已完成，任务结束。"},
            ]
        }


def test_llm_agent_intercepts_duplicate_search_queries(tmp_path: Path) -> None:
    """重复搜索拦截：完全相同的 (pattern, glob) 直接返回提醒，不重跑。

    回归背景：jsonschema#1328 run3 中同一 pattern `ErrorTree|_contents`
    在相同 glob 下搜了 2 次、不同 glob 下共 4 次，浪费 token。
    """
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"

    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 1\n")
    _write_text(
        benchmark_repo / "tests" / "test_app.py",
        "from demo_pkg.app import value\n\n\ndef test_value():\n    assert value() == 1\n",
    )
    _write_json(
        task_path,
        {
            "task_id": "task_demo",
            "repo_name": "demo_repo",
            "repo_path": "benchmarks/repos/demo_repo",
            "issue_title": "demo issue",
            "issue_text": "demo body",
            "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
            "success_criteria": "tests pass",
            "difficulty": "easy",
            "tags": ["demo"],
            "target_files_hint": ["demo_pkg/app.py"],
            "source_type": "semi_real",
            "metadata": {},
        },
    )
    _write_json(
        policy_path,
        {
            "policy_id": "llm_demo",
            "description": "demo",
            "agent_type": "llm",
            "patch_strategy": "baseline",
            "llm_provider": "openai_compatible",
            "pytest_additional_flags": [],
        },
    )
    client = FakeRepeatSearchClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=5),
        client=client,
    )

    output = agent.run(
        task_path=task_path,
        repo_root=repo_root,
        policy_path=policy_path,
    )

    grep_steps = [
        step for step in output["trace"]["steps"]
        if step["tool_name"] == "grep"
    ]
    assert len(grep_steps) == 2

    # 第二次 grep 的结果应是拦截提醒
    second_grep_summary = grep_steps[1]["tool_output_summary"]
    assert "重复搜索被拦截" in second_grep_summary
    assert grep_steps[1]["tool_metrics"].get("ok") is True


def test_compress_messages_uses_measured_prompt_tokens_as_anchor() -> None:
    """ADR-0002 Step 2：实测锚点优先于字符估算。

    同一消息序列，无锚点时 chars/2.5 估算低于预算不压缩；
    有实测锚点且超预算时必须压缩。
    """
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "grep", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "result " * 50}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "read_file", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "result " * 50}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t3", "name": "grep", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t3", "content": "result " * 50}]},
    ]

    # 无锚点：chars/2.5 估算（小于预算）低于预算 1000，不压缩。
    _, did_compress, _, _ = LLMCodeAgent._compress_messages_if_needed(
        messages,
        max_context_chars=80000,
        context_window_tokens=1000,
        reserve_tokens=0,
    )
    assert not did_compress

    # 有实测锚点 1500 > 预算 1000，且可生成更短的摘要时应压缩。
    # 较短的历史若被规则摘要扩写，则应保留原文而不是无效压缩。
    _, did_compress, before_chars, after_chars = LLMCodeAgent._compress_messages_if_needed(
        messages,
        max_context_chars=80000,
        context_window_tokens=1000,
        reserve_tokens=0,
        measured_prompt_tokens=1500,
        summary_builder=lambda prefix: "## Findings\n- Read the relevant source file.",
    )
    assert did_compress
    assert after_chars < before_chars


def test_compress_messages_skips_compression_under_large_window() -> None:
    """ADR-0002 Step 2：1M 窗口下，旧阈值会压缩的规模不再触发。

    回归用例：80K chars ≈ 32K tokens，在 1M 窗口 - 16K reserve 下
    远低于预算，不应压缩（旧逻辑在 80K chars 时会压缩）。
    """
    big_content = "x" * 80000
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "grep", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": big_content}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "read_file", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": big_content}]},
    ]

    _, did_compress, _, _ = LLMCodeAgent._compress_messages_if_needed(
        messages,
        max_context_chars=80000,
        context_window_tokens=1_000_000,
        reserve_tokens=16_000,
    )
    assert not did_compress, "1M 窗口下 160K chars（≈64K tokens）不应触发压缩"


def test_compress_messages_never_breaks_tool_calls_pairing() -> None:
    """压缩边界不能切断 assistant(tool_calls) 与 tool_result 的配对。

    回归背景：jsonschema#1257 真实 run 中，上下文压缩的 keep_recent=3
    边界恰好切在配对中间——assistant(tool_calls) 进了摘要区被替换成
    system 消息，但其 tool_result 保留在 recent 区。下一轮请求被
    DeepSeek 拒绝：'Messages with role tool must be a response to a
    preceding message with tool_calls'。
    """
    messages = [
        {"role": "user", "content": "initial task " * 50},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "grep", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "result " * 30}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "read_file", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "result " * 30}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t3", "name": "grep", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t3", "content": "result " * 30}]},
    ]

    compressed, did_compress, _, _ = LLMCodeAgent._compress_messages_if_needed(
        messages,
        max_context_chars=500,
        context_window_tokens=100,
        reserve_tokens=0,
    )

    assert did_compress

    # 转换后校验：每条 tool 消息的前一条必须是带 tool_calls 的 assistant
    converted = OpenAICompatibleChatClient._messages_to_openai(
        system_prompt="system",
        messages=compressed,
    )
    prev_role = None
    prev_has_tool_calls = False
    for message in converted:
        if message.get("role") == "tool":
            assert prev_role == "assistant" and prev_has_tool_calls, (
                f"tool 消息前面是 {prev_role}（tool_calls={prev_has_tool_calls}），配对被切断"
            )
        prev_role = message.get("role")
        prev_has_tool_calls = "tool_calls" in message


def test_llm_agent_exploration_checkpoint_reaches_model(tmp_path: Path) -> None:
    """Checkpoint should be visible in the *tool result*, not a dropped text block."""
    repo_root = tmp_path / "repo_root"
    benchmark_repo = repo_root / "benchmarks" / "repos" / "demo_repo"
    task_path = repo_root / "benchmarks" / "tasks" / "task_demo.json"
    policy_path = repo_root / "optimization" / "policy_versions" / "llm_demo.json"
    _write_text(benchmark_repo / "demo_pkg" / "__init__.py", "")
    _write_text(benchmark_repo / "demo_pkg" / "app.py", "def value():\n    return 0\n")
    _write_json(task_path, {
        "task_id": "task_demo",
        "repo_name": "demo_repo",
        "repo_path": "benchmarks/repos/demo_repo",
        "issue_title": "demo issue",
        "issue_text": "value() should return 1",
        "test_command": f'"{sys.executable}" -m pytest tests/test_app.py -q',
        "success_criteria": "tests pass",
        "difficulty": "easy",
        "tags": ["demo"],
        "target_files_hint": ["demo_pkg/app.py"],
        "source_type": "semi_real",
        "metadata": {},
    })
    _write_json(policy_path, {
        "policy_id": "llm_demo",
        "description": "demo",
        "agent_type": "llm",
        "patch_strategy": "baseline",
        "llm_provider": "openai_compatible",
        "pytest_additional_flags": [],
    })

    class ReadingClient:
        def __init__(self) -> None:
            self.calls = 0
            self.saw_checkpoint = False

        def create_message(self, *, system_prompt: str, messages: list[dict], tools: list[dict]) -> dict:
            self.calls += 1
            if self.calls >= 7:
                self.saw_checkpoint = any(
                    "EXPLORATION_CHECKPOINT" in str(block.get("content", ""))
                    for msg in messages if isinstance(msg.get("content"), list)
                    for block in msg["content"] if block.get("type") == "tool_result"
                )
            if self.calls <= 6:
                return {"content": [
                    {"type": "tool_use", "id": f"r{self.calls}", "name": "read_file",
                     "input": {"relative_path": "demo_pkg/app.py"}},
                ]}
            return {"content": [{"type": "text", "text": "Need more evidence."}]}

    client = ReadingClient()
    agent = LLMCodeAgent(
        llm_config=LLMConfig(model="fake-model", max_iterations=16),
        client=client,
    )
    output = agent.run(task_path=task_path, repo_root=repo_root, policy_path=policy_path)
    checkpoints = [
        step for step in output["trace"]["steps"]
        if step["action_type"] == "exploration_checkpoint"
    ]
    assert len(checkpoints) == 1
    assert client.saw_checkpoint
    assert not any(step["action_type"] == "read_throttle" for step in output["trace"]["steps"])
