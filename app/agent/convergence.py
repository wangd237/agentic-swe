"""Weak-constraint autonomous convergence monitor: budget/state visibility and soft checkpoints."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


AUTONOMOUS_CONVERGENCE_SYSTEM_GUIDANCE = (
    "\nKeep edits strictly scoped to production source code needed to fix the issue; "
    "do not modify tests, changelogs, or documentation unless the task explicitly asks for them, "
    "even if repository contributor checklists (such as AGENTS.md) suggest doing so. "
    "Use the [STATE] turn and verification status line to pace exploration, verification, and clean finalization. "
    "When core behavior and direct regressions are verified, stop instead of running unrelated suites or unavailable linters."
)


@dataclass
class AutonomousConvergenceMonitor:
    """Tracks budget, verified-patch state, and post-patch/post-repro convergence checkpoints.

    Advisory only: never blocks tools or forces auto-finalization.
    """

    max_iterations: int
    post_patch_idle_threshold: int = 3
    post_repro_explore_threshold: int = 5
    budget_guard_remaining_threshold: int = 5
    max_post_patch_checkpoints: int = 2

    wall_clock_budget_sec: float | None = None
    env_blocked_probes: int = 0
    unknown_probes: int = 0
    probes_passed: int = 0
    probes_failed: int = 0
    last_verified_good_gen: int | None = None
    post_patch_idle_turns: int = 0
    post_repro_turns_without_patch: int = 0

    post_repro_checkpoint_triggered: bool = False
    verified_state_guard_triggered: bool = False
    post_patch_checkpoint_count: int = 0
    _post_patch_triggered_gens: set[int] = field(default_factory=set, repr=False)
    trigger_events: list[dict[str, Any]] = field(default_factory=list)

    def _configured_test_status(
        self,
        *,
        workspace_generation: int,
        last_full_verified_generation: int | None,
        last_full_verified_exit_code: int | None,
    ) -> str:
        if workspace_generation == 0:
            return "NOT_RUN"
        if last_full_verified_generation == workspace_generation:
            if last_full_verified_exit_code == 0:
                return "PASS"
            if last_full_verified_exit_code is not None:
                return f"FAIL(exit={last_full_verified_exit_code})"
        if last_full_verified_generation is not None:
            return f"STALE(gen={last_full_verified_generation})"
        return "NOT_RUN"

    def observe_turn(
        self,
        *,
        iteration_index: int,
        workspace_generation: int,
        has_reproduction_evidence: bool,
        modified_files: list[str],
        last_full_verified_generation: int | None,
        last_full_verified_exit_code: int | None,
        unresolved_probes_count: int,
        turn_had_write: bool,
        turn_probe_outcomes: list[str | tuple[bool, bool]],
        elapsed_sec: float = 0.0,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Update convergence state for the completed turn and return (state_line, checkpoints).

        `turn_probe_outcomes` contains evidence verdicts; legacy tuples remain accepted.
        """
        turn_num = iteration_index + 1
        remaining = max(0, self.max_iterations - turn_num)

        turn_had_probe_failure = False
        time_remaining = (max(0.0, self.wall_clock_budget_sec - elapsed_sec)
                          if self.wall_clock_budget_sec is not None else None)
        time_low = (time_remaining is not None and
                    time_remaining <= min(180.0, self.wall_clock_budget_sec * 0.15))
        for outcome in turn_probe_outcomes:
            if isinstance(outcome, tuple):
                outcome = "passed" if outcome[0] else "failed"
            if outcome == "passed":
                self.probes_passed += 1
            elif outcome == "failed":
                self.probes_failed += 1
                turn_had_probe_failure = True
            elif outcome == "blocked":
                self.env_blocked_probes += 1
            else:
                self.unknown_probes += 1

        test_status = self._configured_test_status(
            workspace_generation=workspace_generation,
            last_full_verified_generation=last_full_verified_generation,
            last_full_verified_exit_code=last_full_verified_exit_code,
        )
        current_gen_verified_pass = (
            workspace_generation > 0
            and test_status == "PASS"
            and unresolved_probes_count == 0
        )
        if current_gen_verified_pass:
            self.last_verified_good_gen = workspace_generation

        # Track pre-patch post-reproduction exploration turns
        if workspace_generation == 0 and has_reproduction_evidence and not turn_had_write:
            self.post_repro_turns_without_patch += 1
        else:
            self.post_repro_turns_without_patch = 0

        # Track post-patch idle / diminishing-return turns on an already-passing generation
        if current_gen_verified_pass and not turn_had_write and not turn_had_probe_failure:
            self.post_patch_idle_turns += 1
        else:
            self.post_patch_idle_turns = 0

        file_count = len(modified_files)
        state_line = (
            f"[STATE] turn={turn_num}/{self.max_iterations} (remaining={remaining}) | "
            f"patch_gen={workspace_generation} ({file_count} {'file' if file_count == 1 else 'files'}) | "
            f"configured_test={test_status} | "
            f"probes_passed={self.probes_passed} | "
            f"unresolved_probes={unresolved_probes_count}"
        )

        if time_remaining is not None:
            state_line += f" | time_remaining={time_remaining:.0f}s"
        if self.env_blocked_probes or self.unknown_probes:
            state_line += f" | blocked_probes={self.env_blocked_probes} | unknown_probes={self.unknown_probes}"

        checkpoints: list[dict[str, Any]] = []

        # 1. Pre-patch post-reproduction convergence checkpoint
        if (
            workspace_generation == 0
            and not self.post_repro_checkpoint_triggered
            and self.post_repro_turns_without_patch >= self.post_repro_explore_threshold
            and remaining > 0
        ):
            self.post_repro_checkpoint_triggered = True
            msg = (
                f"[CONVERGENCE_CHECKPOINT] You already have reproduction evidence and have spent "
                f"{self.post_repro_turns_without_patch} turns exploring without writing a patch "
                f"(turn {turn_num}/{self.max_iterations}). Form your best hypothesis from the evidence "
                "gathered so far and apply a minimal production edit with edit_file, then verify."
            )
            event = {
                "kind": "post_repro_checkpoint",
                "turn": turn_num,
                "workspace_generation": workspace_generation,
                "message": msg,
            }
            self.trigger_events.append(event)
            checkpoints.append(event)

        # 2. Post-patch sufficiency checkpoint (advisory, preserves genuine regression discovery)
        if (
            current_gen_verified_pass
            and self.post_patch_idle_turns >= self.post_patch_idle_threshold
            and workspace_generation not in self._post_patch_triggered_gens
            and self.post_patch_checkpoint_count < self.max_post_patch_checkpoints
            and remaining > 0
        ):
            self._post_patch_triggered_gens.add(workspace_generation)
            self.post_patch_checkpoint_count += 1
            msg = (
                f"[CONVERGENCE_CHECKPOINT] Your current patch (gen={workspace_generation}) has already "
                f"passed the configured test, and the last {self.post_patch_idle_turns} turns produced "
                "no new edits or product-defect findings. Before taking another tool call, briefly state: "
                "(1) what specific issue-related edge case or regression remains unverified, or "
                "(2) if core evidence is already sufficient, review the diff (if not yet reviewed) and finish now. "
                "Avoid running unrelated test suites or unavailable linters. Report peripheral test environment limits instead of repeatedly debugging them when core verification is sufficient."
            )
            event = {
                "kind": "post_patch_checkpoint",
                "turn": turn_num,
                "workspace_generation": workspace_generation,
                "idle_turns": self.post_patch_idle_turns,
                "message": msg,
            }
            self.trigger_events.append(event)
            checkpoints.append(event)

        # 3. Late-budget verified-state guard
        if (
            self.last_verified_good_gen is not None
            and not self.verified_state_guard_triggered
            and (0 < remaining <= self.budget_guard_remaining_threshold or time_low)
        ):
            self.verified_state_guard_triggered = True
            msg = (
                "[BUDGET_GUARD] "
                + (f"Only {time_remaining:.0f}s remain. " if time_low else "")
                + f"Only {remaining} turns remain and you previously obtained a verified passing "
                f"patch (gen={self.last_verified_good_gen}). Check whether that generation is still current. Avoid risky "
                "whole-file rewrites (write_file), repeated undo rollbacks, or edits outside production "
                "source files. Prefer a focused check or finalize cleanly now. Report peripheral environment limitations rather than repeatedly debugging them."
            )
            event = {
                "kind": "verified_state_guard",
                "turn": turn_num,
                "remaining": remaining,
                "last_verified_good_gen": self.last_verified_good_gen,
                "message": msg,
            }
            self.trigger_events.append(event)
            checkpoints.append(event)

        return state_line, checkpoints

    def metrics(self) -> dict[str, Any]:
        return {
            "probes_passed": self.probes_passed,
            "probes_failed": self.probes_failed,
            "env_blocked_probes": self.env_blocked_probes,
            "unknown_probes": self.unknown_probes,
            "last_verified_good_gen": self.last_verified_good_gen,
            "post_repro_checkpoint_triggered": self.post_repro_checkpoint_triggered,
            "post_patch_checkpoint_count": self.post_patch_checkpoint_count,
            "verified_state_guard_triggered": self.verified_state_guard_triggered,
            "trigger_events": [
                {k: v for k, v in ev.items() if k != "message"}
                for ev in self.trigger_events
            ],
        }
