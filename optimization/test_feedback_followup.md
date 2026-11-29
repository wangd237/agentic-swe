# Test feedback follow-up (2026-11-29)

## Autonomous stopping and convergence — open research item

In the Fsspec #2311 Weak + evidence run, the target test had passed after LLM call 25. The agent made seven further calls, consuming 324,878 tokens (about 36.4% of the total), without observed new effective repair evidence. This is a trace observation, not proof that stopping at call 25 would have passed the independent evaluator.

Future experiments should measure when repair evidence is sufficient, the information gain of further exploration, repeated verification and unproductive exploration, and the risk of stopping before the repair is complete. No stopping mechanism is introduced in this change.

## Historical offline comparison

The original repository's `.tools/real_issue_evaluator` contains the AnyIO #1391 and Fsspec #2311 traces and message journals. See `test_observation_offline_report_20261129.md` for the offline replay. Full structured stdout/stderr is absent, so reconstructed feedback lengths use the historical excerpts and are marked approximate.

## Next real issue experiment — preparation status

Candidate tasks from the frozen full real-issue pool: **Trio #3261** (exception cause/context behavior) and **Fsspec #2456** (state after failed upload). They exercise distinct reasoning challenges, have reviewed visible reproducers and recorded two-round admission matrices. Their Agent-visible commands were run in locked images and both reproduced the target failure. The new development-four and remaining-frozen-sixteen manifests record membership without changing the original frozen-twenty manifest or independent Evaluator standard.

Proposed cells: for each task, A = Strict + rules and B = Strict + evidence. Keep model, budget, tools, initial memory, container image, and independent hidden/P2P/regression evaluation identical within each pair. Use one shared task statement and patch delivery rule. Record any environment or delivery correction as a separate protocol version for both cells. Do not launch paid solving before review of the actual environment checks and configuration.

## Local verification limits

The initial collection errors came from worktree-absent test dependencies. The `no_patch` mismatch occurred during concurrent pytest runs sharing a temporary directory and passed in isolation. With existing repository test dependencies supplied locally and the temporary directory set to a writable worktree path, the final full suite passed 457 tests. See the offline report for environment details.
