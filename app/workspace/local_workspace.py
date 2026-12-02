"""Safe local workspace manager for real user repositories.

Key guarantees:
- Never mutates user Git history (no git init / commit / reset / clean).
- Preserves user's pre-existing uncommitted changes and subsequent edits.
- Undo only reverts Agent's own edits and refuses on conflict if a file was
  subsequently modified by the user or an external command.
- Tracks file changes produced by terminal commands separately from Agent edits.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.tools.builtin.common import DEFAULT_IGNORED_DIRS, resolve_repo_path, resolve_repo_relative_path


class EditConflictError(RuntimeError):
    """Raised when undo would overwrite changes made after the Agent's edit."""


@dataclass(frozen=True)
class FileBaseline:
    relative_path: str
    existed: bool
    sha256: str | None
    backup_path: Path | None


@dataclass(frozen=True)
class EditRecord:
    edit_id: int
    relative_path: str
    tool_name: str
    before_existed: bool
    before_sha256: str | None
    before_backup_path: Path | None
    after_existed: bool
    after_sha256: str | None
    timestamp: str


@dataclass
class CommandChangeSummary:
    command: str
    created: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    undo_supported: bool = False

    def has_changes(self) -> bool:
        return bool(self.created or self.modified or self.deleted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "created": list(self.created),
            "modified": list(self.modified),
            "deleted": list(self.deleted),
            "timestamp": self.timestamp,
            "undo_supported": self.undo_supported,
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_state(path: Path) -> tuple[bool, str | None, bytes | None]:
    if not path.exists():
        return False, None, None
    data = path.read_bytes()
    return True, _sha256_bytes(data), data


_SNAP_FILE_RE = re.compile(r"^snap_(\d+)\.bin$")


class LocalWorkspace:
    """Manages safe file edits, diffs, undo, and command-change tracking in any local directory."""

    def __init__(
        self,
        repo_path: str | Path,
        *,
        backup_dir: str | Path | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        self.root = resolve_repo_path(repo_path)
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if backup_dir is not None:
            self.backup_dir = Path(backup_dir).resolve()
            self.backup_dir.mkdir(parents=True, exist_ok=True)
        else:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="agentic-swe-ws-")
            self.backup_dir = Path(self._temp_dir.name)
        self.state_path = Path(state_path).resolve() if state_path is not None else None

        self._baselines: dict[str, FileBaseline] = {}
        self._undo_stack: list[EditRecord] = []
        self._command_changes: list[CommandChangeSummary] = []
        self._command_modified_files: set[str] = set()
        self._next_edit_id = 1
        self._backup_seq = self._scan_max_backup_seq()
        self.generation = 0

        if self.state_path is not None and self.state_path.is_file():
            self.load_state(self.state_path)

    def _scan_max_backup_seq(self) -> int:
        max_seq = 0
        if not self.backup_dir.is_dir():
            return 0
        for child in self.backup_dir.iterdir():
            match = _SNAP_FILE_RE.match(child.name)
            if match:
                max_seq = max(max_seq, int(match.group(1)))
        return max_seq

    def save_state(self, path: str | Path | None = None) -> None:
        target = Path(path).resolve() if path is not None else self.state_path
        if target is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "generation": self.generation,
            "next_edit_id": self._next_edit_id,
            "backup_seq": self._backup_seq,
            "baselines": {
                rel: {
                    "relative_path": b.relative_path,
                    "existed": b.existed,
                    "sha256": b.sha256,
                    "backup_name": b.backup_path.name if b.backup_path is not None else None,
                }
                for rel, b in self._baselines.items()
            },
            "undo_stack": [
                {
                    "edit_id": r.edit_id,
                    "relative_path": r.relative_path,
                    "tool_name": r.tool_name,
                    "before_existed": r.before_existed,
                    "before_sha256": r.before_sha256,
                    "before_backup_name": r.before_backup_path.name if r.before_backup_path is not None else None,
                    "after_existed": r.after_existed,
                    "after_sha256": r.after_sha256,
                    "timestamp": r.timestamp,
                }
                for r in self._undo_stack
            ],
            "command_changes": [c.to_dict() for c in self._command_changes],
            "command_modified_files": sorted(self._command_modified_files),
        }
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)

    def load_state(self, path: str | Path) -> None:
        source = Path(path).resolve()
        if not source.is_file():
            return
        payload = json.loads(source.read_text(encoding="utf-8"))
        self.generation = int(payload.get("generation", 0))
        self._next_edit_id = max(1, int(payload.get("next_edit_id", 1)))
        self._backup_seq = max(self._scan_max_backup_seq(), int(payload.get("backup_seq", 0)))

        self._baselines = {}
        for rel, b in (payload.get("baselines") or {}).items():
            bname = b.get("backup_name")
            self._baselines[rel] = FileBaseline(
                relative_path=b["relative_path"],
                existed=bool(b["existed"]),
                sha256=b.get("sha256"),
                backup_path=(self.backup_dir / bname) if bname else None,
            )

        self._undo_stack = []
        for r in payload.get("undo_stack") or []:
            bname = r.get("before_backup_name")
            self._undo_stack.append(
                EditRecord(
                    edit_id=int(r["edit_id"]),
                    relative_path=r["relative_path"],
                    tool_name=r["tool_name"],
                    before_existed=bool(r["before_existed"]),
                    before_sha256=r.get("before_sha256"),
                    before_backup_path=(self.backup_dir / bname) if bname else None,
                    after_existed=bool(r["after_existed"]),
                    after_sha256=r.get("after_sha256"),
                    timestamp=str(r.get("timestamp", "")),
                )
            )

        self._command_changes = [
            CommandChangeSummary(
                command=c["command"],
                created=list(c.get("created", [])),
                modified=list(c.get("modified", [])),
                deleted=list(c.get("deleted", [])),
                timestamp=str(c.get("timestamp", "")),
                undo_supported=bool(c.get("undo_supported", False)),
            )
            for c in (payload.get("command_changes") or [])
        ]
        self._command_modified_files = set(payload.get("command_modified_files") or [])

    def close(self) -> None:
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def resolve_safe_path(self, relative_path: str | Path) -> tuple[str, Path]:
        """Resolve a path inside workspace root and reject .git internals."""
        target = resolve_repo_relative_path(self.root, relative_path)
        rel = target.relative_to(self.root).as_posix()
        parts = Path(rel).parts
        if ".git" in parts:
            raise ValueError(f"禁止直接修改 .git 内部文件: {rel}")
        return rel, target

    def _save_backup(self, data: bytes) -> Path:
        self._backup_seq += 1
        backup_file = self.backup_dir / f"snap_{self._backup_seq:06d}.bin"
        backup_file.write_bytes(data)
        return backup_file

    def begin_agent_edit(self, relative_path: str | Path) -> dict[str, Any]:
        """Capture pre-edit state before an Agent write/edit tool modifies a file."""
        rel, target = self.resolve_safe_path(relative_path)
        existed, digest, data = _file_state(target)
        backup_path = self._save_backup(data) if (existed and data is not None) else None

        if rel not in self._baselines:
            self._baselines[rel] = FileBaseline(
                relative_path=rel,
                existed=existed,
                sha256=digest,
                backup_path=backup_path,
            )

        return {
            "relative_path": rel,
            "target_path": target,
            "before_existed": existed,
            "before_sha256": digest,
            "before_backup_path": backup_path,
        }

    def finish_agent_edit(
        self,
        pre_state: dict[str, Any],
        *,
        tool_name: str,
    ) -> EditRecord | None:
        """Record post-edit state after an Agent write/edit tool completes."""
        rel = pre_state["relative_path"]
        target: Path = pre_state["target_path"]
        after_existed, after_sha256, _ = _file_state(target)

        if (
            after_existed == pre_state["before_existed"]
            and after_sha256 == pre_state["before_sha256"]
        ):
            return None

        record = EditRecord(
            edit_id=self._next_edit_id,
            relative_path=rel,
            tool_name=tool_name,
            before_existed=pre_state["before_existed"],
            before_sha256=pre_state["before_sha256"],
            before_backup_path=pre_state["before_backup_path"],
            after_existed=after_existed,
            after_sha256=after_sha256,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._next_edit_id += 1
        self._undo_stack.append(record)
        self.generation += 1
        self.save_state()
        return record

    def undo_last_edit(self) -> EditRecord:
        """Revert only the last Agent edit; refuse if modified subsequently."""
        if not self._undo_stack:
            raise RuntimeError("没有可撤销的 Agent 编辑记录。")

        record = self._undo_stack[-1]
        _, target = self.resolve_safe_path(record.relative_path)
        current_existed, current_sha256, _ = _file_state(target)

        if current_existed != record.after_existed or (
            current_existed and current_sha256 != record.after_sha256
        ):
            raise EditConflictError(
                f"文件 {record.relative_path} 在 Agent 编辑后已被外部或用户修改，已拒绝撤销以保护后续更改。"
            )

        if not record.before_existed:
            if target.exists():
                target.unlink()
        else:
            if record.before_backup_path is None or not record.before_backup_path.is_file():
                raise RuntimeError(f"缺少文件备份，无法恢复: {record.relative_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(record.before_backup_path.read_bytes())

        self._undo_stack.pop()
        self.generation += 1
        self.save_state()
        return record

    def agent_changed_files(self) -> list[str]:
        """Return files currently differing from their pre-Agent session baseline."""
        changed: list[str] = []
        for rel, baseline in sorted(self._baselines.items()):
            target = self.root / rel
            cur_existed, cur_sha, _ = _file_state(target)
            if cur_existed != baseline.existed or cur_sha != baseline.sha256:
                changed.append(rel)
        return changed

    def diff_agent_changes(self) -> tuple[str, list[str]]:
        """Generate unified diff strictly for Agent-modified files since session start."""
        diffs: list[str] = []
        changed: list[str] = []
        for rel, baseline in sorted(self._baselines.items()):
            target = self.root / rel
            cur_existed, cur_sha, cur_bytes = _file_state(target)
            if cur_existed == baseline.existed and cur_sha == baseline.sha256:
                continue
            changed.append(rel)

            old_bytes = (
                baseline.backup_path.read_bytes()
                if (baseline.existed and baseline.backup_path and baseline.backup_path.is_file())
                else b""
            )
            new_bytes = cur_bytes if (cur_existed and cur_bytes is not None) else b""

            old_lines = old_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
            new_lines = new_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
            fromfile = f"a/{rel}" if baseline.existed else "/dev/null"
            tofile = f"b/{rel}" if cur_existed else "/dev/null"
            file_diff = "".join(
                difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile)
            )
            if file_diff:
                diffs.append(file_diff)

        return "".join(diffs), changed

    def capture_tree_state(self) -> dict[str, tuple[int, int]]:
        """Capture lightweight (mtime_ns, size) map for non-ignored workspace files."""
        snapshot: dict[str, tuple[int, int]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [
                name
                for name in dirnames
                if name not in DEFAULT_IGNORED_DIRS
                and not name.startswith(".pytest_tmp")
                and not name.endswith(".egg-info")
            ]
            base = Path(dirpath)
            for filename in filenames:
                file_path = base / filename
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                rel = file_path.relative_to(self.root).as_posix()
                snapshot[rel] = (stat.st_mtime_ns, stat.st_size)
        return snapshot

    def record_command_changes(
        self,
        before: dict[str, tuple[int, int]],
        after: dict[str, tuple[int, int]],
        *,
        command: str,
    ) -> CommandChangeSummary:
        """Diff two tree snapshots to track files modified by a terminal command."""
        created = sorted(path for path in after if path not in before)
        deleted = sorted(path for path in before if path not in after)
        modified = sorted(
            path for path in after if path in before and after[path] != before[path]
        )
        summary = CommandChangeSummary(
            command=command,
            created=created,
            modified=modified,
            deleted=deleted,
        )
        if summary.has_changes():
            self._command_changes.append(summary)
            self._command_modified_files.update(created)
            self._command_modified_files.update(modified)
            self._command_modified_files.update(deleted)
            self.generation += 1
            self.save_state()
        return summary

    @property
    def undo_depth(self) -> int:
        return len(self._undo_stack)

    @property
    def command_modified_files(self) -> list[str]:
        return sorted(self._command_modified_files)

    @property
    def command_change_history(self) -> list[CommandChangeSummary]:
        return list(self._command_changes)
