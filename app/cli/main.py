"""Interactive CLI for the general-purpose local Coding Agent (`agentic-swe`)."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from app.agent.loop import AgentLoop
from app.core.config import AgentConfig
from app.llm.config import LLMConfig
from app.session.session import Session, SessionEvent, default_sessions_root
from app.tools.builtin.show_diff import show_diff
from app.tools.permissions import ApprovalResponse, PermissionEvaluation
from app.workspace import EditConflictError

HELP_TEXT = """可用命令:
  /diff      查看当前会话中 Agent 修改的文件 diff（以及终端命令修改记录）
  /undo      撤销最近一次 Agent 文件编辑（用户后续修改过时会拒绝覆盖）
  /status    查看当前会话状态（轮次、Token、已改动文件、会话授权）
  /sessions  列出最近保存的会话
  /help      显示帮助
  /exit      退出并显示恢复命令（也可用 /quit）
"""


def list_saved_sessions(sessions_root: Path | None = None, *, limit: int = 15) -> list[dict[str, Any]]:
    root = sessions_root or default_sessions_root()
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for child in root.iterdir():
        meta_path = child / "session.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["session_dir"] = str(child)
            items.append(meta)
        except (OSError, json.JSONDecodeError):
            continue
    items.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
    return items[:limit]


def resolve_session_dir(resume_arg: str, sessions_root: Path | None = None) -> Path:
    candidate = Path(resume_arg)
    if candidate.is_dir() and (candidate / "session.json").is_file():
        return candidate.resolve()
    root = sessions_root or default_sessions_root()
    by_id = root / resume_arg
    if by_id.is_dir() and (by_id / "session.json").is_file():
        return by_id.resolve()
    raise FileNotFoundError(f"未找到可恢复的会话: {resume_arg}")


def _format_tool_input_preview(tool_name: str, tool_input: dict[str, Any]) -> str:
    if tool_name == "run_command":
        return str(tool_input.get("command", ""))[:120]
    if tool_name in {"read_file", "edit_file", "write_file"}:
        return str(tool_input.get("relative_path", ""))
    if tool_name == "grep":
        return f"pattern={tool_input.get('pattern', '')!r}"
    if tool_name == "run_probe":
        code = str(tool_input.get("code", "")).replace("\n", " ")
        return code[:100]
    return json.dumps(tool_input, ensure_ascii=False)[:100]


def make_cli_approver(
    *,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> Callable[[PermissionEvaluation, str, dict[str, Any]], ApprovalResponse]:
    def approver(
        evaluation: PermissionEvaluation,
        tool_name: str,
        tool_input: dict[str, Any],
    ) -> ApprovalResponse:
        preview = _format_tool_input_preview(tool_name, tool_input)
        out.write(f"\n[审批请求] {tool_name}: {preview}\n")
        out.write(f"  原因: {evaluation.reason}\n")
        if evaluation.scope_key:
            prompt = f"  选择 [y]允许本次 / [s]本会话允许({evaluation.scope_key}) / [n]拒绝: "
        else:
            prompt = "  选择 [y]允许本次 / [n]拒绝（该命令不支持会话级授权）: "
        out.flush()
        try:
            answer = input_fn(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            out.write("\n")
            return "deny"
        if answer in {"y", "yes"}:
            return "allow_once"
        if answer in {"s", "session"} and evaluation.scope_key:
            return "allow_session"
        return "deny"

    return approver


def handle_slash_command(
    raw: str,
    session: Session,
    *,
    out: TextIO,
    sessions_root: Path | None = None,
) -> bool:
    """Handle built-in CLI slash command. Returns True if CLI should exit."""
    cmd = raw.strip().split()[0].lower()
    if cmd in {"/exit", "/quit"}:
        out.write(f"会话已保存。恢复命令: agentic-swe --resume {session.session_id}\n")
        return True
    if cmd == "/help":
        out.write(HELP_TEXT)
        return False
    if cmd == "/diff":
        res = show_diff(str(session.repo_path), workspace=session.workspace)
        data = res.get("data", {})
        out.write(res.get("summary", "") + "\n")
        diff_text = data.get("diff_text", "")
        if diff_text:
            out.write(diff_text)
            if not diff_text.endswith("\n"):
                out.write("\n")
        cmd_files = data.get("command_modified_files") or []
        if cmd_files:
            out.write("终端命令修改过的文件（不在 Agent undo 范围内）: " + ", ".join(cmd_files) + "\n")
        return False
    if cmd == "/undo":
        try:
            rec = session.workspace.undo_last_edit()
            out.write(f"已撤销 Agent 对 {rec.relative_path} 的编辑 (edit_id={rec.edit_id})。\n")
        except (EditConflictError, RuntimeError, ValueError) as exc:
            out.write(f"无法撤销: {exc}\n")
        return False
    if cmd == "/status":
        env_info = session.env_resolver.describe()
        changed = session.workspace.agent_changed_files()
        grants = sorted(session.permission_policy.session_grants)
        out.write(
            f"Session: {session.session_id}\n"
            f"Workspace: {session.repo_path}\n"
            f"Python: {env_info['python_executable']}\n"
            f"Model: {session.config.llm.model} | Approval: {session.config.approval_mode}\n"
            f"LLM Calls: {session.total_llm_calls} | Tokens: {session.total_tokens} | Tools: {session.total_tool_calls}\n"
            f"Agent Changed Files: {', '.join(changed) if changed else '(none)'}\n"
            f"Session Grants: {', '.join(grants) if grants else '(none)'}\n"
        )
        return False
    if cmd == "/sessions":
        saved = list_saved_sessions(sessions_root)
        if not saved:
            out.write("暂无已保存会话。\n")
            return False
        for item in saved:
            out.write(
                f"  {item.get('session_id')}  model={item.get('model')}  "
                f"calls={item.get('total_llm_calls', 0)}  repo={item.get('repo_path')}\n"
            )
        return False

    out.write(f"未知命令: {cmd}（输入 /help 查看可用命令）\n")
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentic-swe",
        description="General-purpose local Coding Agent CLI.",
    )
    parser.add_argument("--cwd", type=Path, default=None, help="Target local project directory (default: current dir).")
    parser.add_argument("--resume", type=str, default=None, help="Resume a saved session by session ID or directory.")
    parser.add_argument("--auto-approve", action="store_true", help="Auto-approve non-destructive writes/commands (hard safety boundaries still apply).")
    parser.add_argument("--max-turns", type=int, default=32, help="Maximum internal LLM steps per user turn.")
    parser.add_argument("--budget-sec", type=float, default=None, help="Optional advisory wall-clock budget per turn in seconds.")
    parser.add_argument(
        "--probe-exclude",
        action="append",
        default=[],
        help="Directory name/glob to exclude when run_probe copies the repository (repeatable or comma-separated).",
    )
    parser.add_argument("--no-stream", action="store_true", help="Disable streaming text output.")
    parser.add_argument("--list-sessions", action="store_true", help="List saved sessions and exit.")
    parser.add_argument("--once", type=str, default=None, help="Run a single user request non-interactively and exit.")
    parser.add_argument("prompt", nargs="*", help="Optional single-shot prompt.")
    return parser


def run_cli(
    argv: list[str] | None = None,
    *,
    client: Any | None = None,
    input_fn: Callable[[str], str] = input,
    out: TextIO | None = None,
    sessions_root: Path | None = None,
) -> int:
    stream_out = out if out is not None else sys.stdout
    args = build_parser().parse_args(argv)

    if args.list_sessions:
        saved = list_saved_sessions(sessions_root)
        if not saved:
            stream_out.write("暂无已保存会话。\n")
        else:
            for item in saved:
                stream_out.write(
                    f"{item.get('session_id')}\t{item.get('updated_at', '')}\t{item.get('repo_path', '')}\n"
                )
        return 0

    repo_path = (args.cwd or Path.cwd()).resolve()
    # Load .env from target repo -> package root -> ~/.agentic_swe
    LLMConfig.load_env_file(repo_path)
    LLMConfig.load_env_file(Path(__file__).resolve().parents[2])
    LLMConfig.load_env_file(Path.home() / ".agentic_swe")

    probe_excludes: list[str] = []
    for raw_item in args.probe_exclude or []:
        for part in str(raw_item).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in probe_excludes:
                probe_excludes.append(cleaned)

    approval_mode = "auto" if args.auto_approve else "ask"
    config = AgentConfig.from_env(
        max_turns=args.max_turns,
        wall_clock_budget_sec=args.budget_sec,
        approval_mode=approval_mode,
        probe_exclude_dirs=tuple(probe_excludes),
    )

    approver = make_cli_approver(input_fn=input_fn, out=stream_out) if approval_mode == "ask" else None

    streamed_any_delta = False

    def on_event(event: SessionEvent) -> None:
        nonlocal streamed_any_delta
        if event.kind == "text_delta":
            streamed_any_delta = True
            stream_out.write(event.data.get("text", ""))
            stream_out.flush()
        elif event.kind == "assistant_text":
            if streamed_any_delta:
                stream_out.write("\n")
                streamed_any_delta = False
            else:
                stream_out.write(event.data.get("text", "") + "\n")
            stream_out.flush()
        elif event.kind == "tool_call":
            if streamed_any_delta:
                stream_out.write("\n")
                streamed_any_delta = False
            preview = _format_tool_input_preview(event.data["name"], event.data.get("input", {}))
            stream_out.write(f"  [tool] {event.data['name']}({preview})\n")
            stream_out.flush()
        elif event.kind == "tool_result":
            status = "ok" if event.data.get("ok") else "fail"
            stream_out.write(f"    -> {status}: {event.data.get('summary', '')}\n")
            stream_out.flush()
        elif event.kind == "context_compaction":
            stream_out.write("  [context] 已自动压缩较早上下文以控制窗口占用。\n")
            stream_out.flush()

    if args.resume:
        sdir = resolve_session_dir(args.resume, sessions_root=sessions_root)
        session = Session.resume(sdir, config=config, approver=approver, on_event=on_event)
    else:
        custom_dir = None
        if sessions_root is not None:
            from datetime import datetime, timezone
            import uuid

            sid = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid.uuid4().hex[:6]
            custom_dir = sessions_root / sid
        else:
            sid = None
        session = Session(
            repo_path,
            config=config,
            session_id=sid,
            session_dir=custom_dir,
            approver=approver,
            on_event=on_event,
        )

    try:
        loop = AgentLoop(session, client=client)
        use_stream = not args.no_stream

        def execute_one_turn(user_text: str) -> None:
            nonlocal streamed_any_delta
            streamed_any_delta = False
            cancelled = False
            prev_handler = None
            in_main_thread = True
            try:
                def _on_sigint(_signum: int, _frame: Any) -> None:
                    nonlocal cancelled
                    cancelled = True
                    stream_out.write("\n[中断] 正在优雅停止当前轮次...\n")
                    stream_out.flush()

                prev_handler = signal.signal(signal.SIGINT, _on_sigint)
            except ValueError:
                in_main_thread = False

            try:
                res = loop.run_turn(user_text, stream=use_stream, cancel_check=lambda: cancelled)
            finally:
                if in_main_thread and prev_handler is not None:
                    signal.signal(signal.SIGINT, prev_handler)

            if streamed_any_delta:
                stream_out.write("\n")
                streamed_any_delta = False
            stream_out.write(
                f"[done] status={res.stopped_reason} | steps={res.turns_used} | "
                f"tokens={res.total_tokens} | elapsed={res.elapsed_sec}s"
                + (f" | changed={', '.join(res.changed_files)}" if res.changed_files else "")
                + "\n"
            )
            stream_out.flush()

        single_shot = args.once or (" ".join(args.prompt).strip() if args.prompt else None)
        if single_shot:
            execute_one_turn(single_shot)
            return 0

        env_info = session.env_resolver.describe()
        stream_out.write(
            f"agentic-swe | session={session.session_id}\n"
            f"workspace={session.repo_path}\n"
            f"python={env_info['python_executable']} | model={config.llm.model} | approval={config.approval_mode}\n"
            "输入自然语言需求开始交互，输入 /help 查看命令，Ctrl+C 可中断当前任务。\n\n"
        )
        stream_out.flush()

        while True:
            try:
                user_text = input_fn("you> ").strip()
            except (EOFError, KeyboardInterrupt):
                stream_out.write(f"\n会话已保存。恢复命令: agentic-swe --resume {session.session_id}\n")
                break
            if not user_text:
                continue
            if user_text.startswith("/"):
                if handle_slash_command(user_text, session, out=stream_out, sessions_root=sessions_root):
                    break
                continue
            execute_one_turn(user_text)
        return 0
    finally:
        session.close()


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)
