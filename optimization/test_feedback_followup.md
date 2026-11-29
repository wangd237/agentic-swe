# Test feedback follow-up (2026-11-29)

## Autonomous stopping and convergence — open research item

In the Fsspec #2311 Weak + evidence run, the target test had passed after LLM call 25. The agent made seven further calls, consuming 324,878 tokens (about 36.4% of the total), without observed new effective repair evidence. This is a trace observation, not proof that stopping at call 25 would have passed the independent evaluator.

Future experiments should measure when repair evidence is sufficient, the information gain of further exploration, repeated verification and unproductive exploration, and the risk of stopping before the repair is complete. No stopping mechanism is introduced in this change.

## Historical offline comparison

The current worktree contains the public AnyIO #1391 and Fsspec #2311 task definitions, but not the raw tool output from the cited Weak + evidence trajectories. Consequently an accurate per-run comparison of assertions, secondary exceptions, redundancy, comparability, and character counts is pending. Synthetic tests establish that the new observation retains both an assertion and a cleanup exception, and refuses deltas when test contents or observed node sets differ. They are not substitutes for the requested historical replay.

## Next real issue experiment — preparation status

Candidate tasks from the frozen full real-issue pool: **Trio #3261** (exception cause/context behavior) and **Fsspec #2456** (state after failed upload). They exercise distinct reasoning challenges, have reviewed visible reproducers and recorded two-round admission matrices. Selection remains provisional until the Agent-visible commands are run in their locked environments and the 18-task remaining pool is reconciled with the actual development-set manifest. No frozen task or independent Evaluator standard was changed here.

Proposed cells: for each task, A = Strict + rules and B = Strict + evidence. Keep model, budget, tools, initial memory, container image, and independent hidden/P2P/regression evaluation identical within each pair. Use one shared task statement and patch delivery rule. Record any environment or delivery correction as a separate protocol version for both cells. Do not launch paid solving before review of the actual environment checks and configuration.

## Local verification limits

The selected feedback, executor, and LLM verification suites passed 37 tests. A full `python -m pytest -q` attempt stopped during collection with 45 import errors because modules imported from `scripts` are absent from this worktree. A targeted `test_llm_agent.py` run had 60 passes and one `no_patch` versus `failed_tests` failure in the current local Python environment; its cause has not been established. Full engineering regression and locked-container Agent-visible checks remain outstanding.
