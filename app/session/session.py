"""Multi-turn coding session state, persistence, and event bus."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.core.config import AgentConfig
from app.core.state import AgentState
from app.runtime.message_journal import MessageJournal
from app.tools.permissions import ApprovalResponse, PermissionEvaluation, PermissionPolicy
from app.workspace import LocalWorkspace, ProjectEnvResolver


@dataclass(frozen=True)
class SessionEvent:
    kind: str
    data: dict[str, Any]
    timestamp: str


def default_sessions_root() -> Path:
    return Path.home() / ".agentic_swe" / "sessions"


class Session:
    """Holds shared workspace, messages, permissions, and telemetry across multiple user turns."""

    def __init__(
        self,
        repo_path: str | Path,
        *,
        config: AgentConfig | None = None,
        session_id: str | None = None,
        session_dir: str | Path | None = None,
        approver: Callable[[PermissionEvaluation, str, dict[str, Any]], ApprovalResponse] | None = None,
        on_event: Callable[[SessionEvent], None] | None = None,
        workspace: Any | None = None,
    ) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.config = config or AgentConfig()
        self.session_id = session_id or (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid.uuid4().hex[:6]
        )
        self.session_dir = (
            Path(session_dir).resolve()
            if session_dir is not None
            else (default_sessions_root() / self.session_id)
        )
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.tool_outputs_dir = self.session_dir / "tool_outputs"
        self.backups_dir = self.session_dir / "backups"

        self.workspace: Any = (
            workspace
            if workspace is not None
            else LocalWorkspace(
                self.repo_path,
                backup_dir=self.backups_dir,
                state_path=self.session_dir / "workspace_state.json",
            )
        )
        self.env_resolver = ProjectEnvResolver(
            self.repo_path,
            explicit_command=self.config.explicit_test_command,
        )
        self.permission_policy = PermissionPolicy(
            workspace_root=self.repo_path,
            approval_mode=self.config.approval_mode,
            approver=approver,
        )
        self.journal = MessageJournal(self.session_dir / "messages.jsonl")
        self.metrics_path = self.session_dir / "metrics.jsonl"
        self.meta_path = self.session_dir / "session.json"
        self.on_event = on_event

        self.messages: list[dict[str, Any]] = []
        self.state = AgentState()
        self.total_llm_calls = 0
        self.total_tokens = 0
        self.prompt_tokens = 0
        self.total_tool_calls = 0
        self.created_at = datetime.now(timezone.utc).isoformat()
        self._save_meta()

    def _save_meta(self) -> None:
        payload = {
            "session_id": self.session_id,
            "repo_path": str(self.repo_path),
            "created_at": self.created_at,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "model": self.config.llm.model,
            "approval_mode": self.config.approval_mode,
            "total_llm_calls": self.total_llm_calls,
            "total_tokens": self.total_tokens,
            "total_tool_calls": self.total_tool_calls,
        }
        self.meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def emit(self, kind: str, **data: Any) -> None:
        if self.on_event is None:
            return
        self.on_event(
            SessionEvent(
                kind=kind,
                data=data,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        )

    def sync_messages(self, *, reason: str = "message_update", metadata: dict[str, Any] | None = None) -> None:
        self.journal.sync(self.messages, reason=reason, metadata=metadata)
        self._save_meta()

    def record_turn_metrics(self, entry: dict[str, Any]) -> None:
        row = {"timestamp": datetime.now(timezone.utc).isoformat(), **entry}
        with self.metrics_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self._save_meta()

    @classmethod
    def resume(
        cls,
        session_dir: str | Path,
        *,
        config: AgentConfig | None = None,
        approver: Callable[[PermissionEvaluation, str, dict[str, Any]], ApprovalResponse] | None = None,
        on_event: Callable[[SessionEvent], None] | None = None,
    ) -> "Session":
        """Resume an existing session from its persisted metadata and MessageJournal."""
        sdir = Path(session_dir).resolve()
        meta_file = sdir / "session.json"
        if not meta_file.is_file():
            raise FileNotFoundError(f"未找到会话元数据: {meta_file}")
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        session = cls(
            meta["repo_path"],
            config=config,
            session_id=meta["session_id"],
            session_dir=sdir,
            approver=approver,
            on_event=on_event,
        )
        session.created_at = meta.get("created_at", session.created_at)
        session.total_llm_calls = int(meta.get("total_llm_calls", 0))
        session.total_tokens = int(meta.get("total_tokens", 0))
        session.total_tool_calls = int(meta.get("total_tool_calls", 0))
        replayed = MessageJournal.replay(sdir / "messages.jsonl")
        session.messages = replayed
        session.journal._active = [dict(m) for m in replayed]
        if (sdir / "messages.jsonl").is_file():
            with (sdir / "messages.jsonl").open("r", encoding="utf-8") as handle:
                session.journal._seq = sum(1 for line in handle if line.endswith("\n"))
        return session

    def close(self) -> None:
        if hasattr(self.workspace, "close"):
            self.workspace.close()
