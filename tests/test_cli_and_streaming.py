"""Tests for streaming LLM client, graceful cancellation, and interactive agentic-swe CLI."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.agent.loop import AgentLoop
from app.cli.main import list_saved_sessions, run_cli
from app.core.config import AgentConfig
from app.llm.client import OpenAICompatibleChatClient
from app.session import Session


class FakeStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self):
        return iter(self._chunks)

    def close(self) -> None:
        self.closed = True


def _chunk(*, text: str | None = None, tool_calls: list[Any] | None = None, usage: Any = None) -> Any:
    delta = SimpleNamespace(content=text, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=usage)


def _tc_delta(index: int, *, tc_id: str | None = None, name: str | None = None, arguments: str | None = None) -> Any:
    return SimpleNamespace(index=index, id=tc_id, function=SimpleNamespace(name=name, arguments=arguments))


def test_openai_client_stream_assembles_text_tool_calls_and_cancels() -> None:
    chunks = [
        _chunk(text="Hel"),
        _chunk(text="lo!"),
        _chunk(tool_calls=[_tc_delta(0, tc_id="c1", name="read_file", arguments='{"relative_path":')]),
        _chunk(tool_calls=[_tc_delta(0, arguments='"a.py"}')]),
        _chunk(usage=SimpleNamespace(total_tokens=42, prompt_tokens=30, completion_tokens=12)),
    ]
    fake_stream = FakeStream(chunks)
    client = OpenAICompatibleChatClient()
    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: fake_stream))
    )

    deltas: list[str] = []
    res = client.create_message_stream(
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        on_text_delta=deltas.append,
    )
    assert deltas == ["Hel", "lo!"]
    assert fake_stream.closed is True
    assert res["usage"]["total_tokens"] == 42
    assert res["content"][0] == {"type": "text", "text": "Hello!"}
    assert res["content"][1] == {
        "type": "tool_use",
        "id": "c1",
        "name": "read_file",
        "input": {"relative_path": "a.py"},
    }

    # Mid-stream cancellation closes stream and drops incomplete tool_use
    cancel_stream = FakeStream(chunks)
    client._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: cancel_stream))
    )
    seen = 0

    def cancel_after_one() -> bool:
        nonlocal seen
        seen += 1
        return seen > 1

    cancelled_res = client.create_message_stream(
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        cancel_check=cancel_after_one,
    )
    assert cancelled_res.get("cancelled") is True
    assert cancel_stream.closed is True
    assert all(b["type"] != "tool_use" for b in cancelled_res["content"])


class FakeStreamingClient:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)

    def create_message_stream(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text_delta=None,
        cancel_check=None,
    ) -> dict[str, Any]:
        resp = self._responses.pop(0) if self._responses else {"content": [{"type": "text", "text": "ok"}]}
        for block in resp.get("content", []):
            if block.get("type") == "text" and on_text_delta is not None:
                text = block["text"]
                mid = max(1, len(text) // 2)
                on_text_delta(text[:mid])
                if cancel_check is not None and cancel_check():
                    return {"content": [{"type": "text", "text": text[:mid]}], "cancelled": True}
                on_text_delta(text[mid:])
        return resp


def test_cli_interactive_approval_slash_commands_and_resume(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    sessions_root = tmp_path / "sessions"

    client = FakeStreamingClient(
        [
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "e1",
                        "name": "edit_file",
                        "input": {
                            "relative_path": "demo.py",
                            "old_string": "VALUE = 1",
                            "new_string": "VALUE = 2",
                        },
                    }
                ],
                "usage": {"total_tokens": 100, "prompt_tokens": 80},
            },
            {
                "content": [{"type": "text", "text": "Updated VALUE to 2."}],
                "usage": {"total_tokens": 110, "prompt_tokens": 90},
            },
        ]
    )

    # Interactive sequence: request edit -> approve for session ('s') -> /diff -> /status -> /undo -> /exit
    inputs = iter(["Update VALUE to 2", "s", "/diff", "/status", "/undo", "/exit"])
    out = io.StringIO()
    rc = run_cli(
        ["--cwd", str(repo)],
        client=client,
        input_fn=lambda _prompt="": next(inputs),
        out=out,
        sessions_root=sessions_root,
    )
    assert rc == 0
    rendered = out.getvalue()
    assert "[审批请求] edit_file: demo.py" in rendered
    assert "Updated VALUE to 2." in rendered
    assert "+VALUE = 2" in rendered
    assert "tool:edit_file" in rendered
    assert "已撤销 Agent 对 demo.py 的编辑" in rendered
    assert (repo / "demo.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    saved = list_saved_sessions(sessions_root)
    assert len(saved) == 1
    sid = saved[0]["session_id"]

    # Resume session in --once mode
    resume_out = io.StringIO()
    resume_client = FakeStreamingClient(
        [{"content": [{"type": "text", "text": "Session resumed cleanly."}], "usage": {"total_tokens": 60, "prompt_tokens": 50}}]
    )
    rc2 = run_cli(
        ["--cwd", str(repo), "--resume", sid, "--once", "Status check"],
        client=resume_client,
        out=resume_out,
        sessions_root=sessions_root,
    )
    assert rc2 == 0
    assert "Session resumed cleanly." in resume_out.getvalue()


def test_agent_loop_stream_cancel_keeps_journal_consistent(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    session = Session(repo, config=AgentConfig(approval_mode="auto"), session_dir=tmp_path / "s")
    try:
        client = FakeStreamingClient([{"content": [{"type": "text", "text": "partial answer here"}]}])
        loop = AgentLoop(session, client=client)
        res = loop.run_turn("hello", stream=True, cancel_check=lambda: True)
        assert res.stopped_reason == "cancelled"
    finally:
        session.close()
