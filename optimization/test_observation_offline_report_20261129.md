# Test Observation offline replay and next experiment preflight

Date: 2026-11-29. No LLM calls were made.

## Engineering regression

The first 45 collection errors came from the integrated worktree lacking the main checkout's `scripts` directory. Adding that existing directory to `PYTHONPATH` resolved a representative import test; copying the main checkout's `scripts` and `evals` into the worktree for local test execution resolved collection. The worktree also lacked `benchmarks/repos/sample_repo`, required by runtime diagnostic tests. These are branch/worktree completeness issues, not failures caused by Test Observation code. The temporary copies were used only as local test fixtures and are not included in the commit.

The earlier `test_llm_agent_classifies_failed_tests_after_patch` mismatch (`no_patch` instead of `failed_tests`) occurred while two pytest processes shared `.pytest_tmp`. Running the test alone with its own `--basetemp` passed. This provides a concrete temporary-directory collision explanation; no assertion or implementation was weakened. The full run with missing directories supplied reached 454 passed, two failed; both failures were permission errors cleaning a sandbox temp directory. Setting `TEMP` and `TMP` to a writable worktree directory made those two tests pass individually. The next full run passed **456/456** in 79.92 seconds. After adding the configuration-fingerprint test, the final full run passed **457/457** in 80.49 seconds.

## Historical feedback replay

Sources: `.tools/weak_evidence_20261129_v1/report.md` and the `trace.json`/`messages.jsonl` paths it names under `.tools/real_issue_evaluator`. The journals contain model-visible tool results and the trace contains `test_evidence` metrics. They do not contain the complete original `run_tests` stdout/stderr as replayable structured data; `tool_outputs` is empty. The replay below uses the historical `output_excerpt`, so its new character counts are *reconstructions*, not exact production output lengths. Workspace contents are only the final snapshots; historical test/config fingerprints cannot be reconstructed per step, so all historical deltas are conservatively marked not comparable.

| Task | Model-visible historical test messages | Old combined feedback characters | Reconstructed single Observation characters |
| --- | ---: | --- | --- |
| Fsspec #2311 | 3 | 6,165 / 6,602 / 1,895 | 3,452 / 3,452 / 1,519 |
| AnyIO #1391 | 5 | 7,457 / 2,163 / 2,493 / 9,198 / 12,028 | 5,127 / 2,224 / 2,224 / 9,062 / 8,388 |

The Fsspec excerpt preserves both `assert fsspec.filesystem("memory").exists("admission-visible.zip")` and the later cleanup `NameError`; the new Observation exposes their order in diagnostic output and has no single `exception` field. The historical failed tool messages included a `failure_summary` plus `TEST_EVIDENCE`; the new evidence-mode serialization emits one `TEST_OBSERVATION` and excludes the old summary. A focused model-payload test checks this. AnyIO's initial plugin registration error is still classified as a startup signal, with no delta. Later AnyIO node-set changes and potential test/config changes cannot be treated as progress; the new comparison requires identical fingerprints, node sets, command/scope, and a completion signal. The historical reports' 287/101 unreported nodes are not evidence of regression.

The last AnyIO evidence event was final-pending and not delivered to the model; its reconstructed 4,204 characters are excluded from the model-visible table. Exact feedback length using full original stdout/stderr remains unknown. No substitute trajectory was generated.

## Candidate admission and locked environment

The task definitions are `real_full_trio_3261` and `real_full_fsspec_2456`; their private Evaluator IDs are `real_trio_3261` and `real_fsspec_2456`. Public single-task exports exist. Both private audits mark authenticity, stable tests, environment lock, runtime isolation, and external scoring true. Their two-round validation matrices have F2P fail-before/pass-after with P2P and hidden checks recorded. This review did not change those checks.

The local locked Agent image IDs match the private `agent_runtime.json` values: Trio `sha256:c8efb4c75e5852302cf4e805108fab92d620109b5bceb65dde97061e952661c2`; Fsspec `sha256:0fa4b58ca8fae1bd15b5802fef218d9aff4d56754fdc8cf886e661c6fbab6ed2`. With network disabled, plugin autoload disabled, and the public export copied to a temporary writable workspace, both public commands launched and each executed exactly one failing target test. Trio failed because the child exception's `__cause__` was `None`; Fsspec failed because `/later` was absent. No plugin conflict or missing dependency appeared. Running Trio directly against a read-only export caused pytest cache write errors; the writable workspace matches the actual Harness setup and required no protocol change.

The independent Evaluator remains separate. Final patch delivery must contain production source changes only, under the Evaluator's permitted source roots; tests, `conftest.py`, config, changelog, and unrelated files must not be included. This statement applies identically to both cells and does not disclose reference code or hidden tests. No protocol correction was needed in this preflight.

## Experiment configuration

The A and B policy JSON files differ only in `policy_id` and `reflection_mode` (`rules` versus `evidence`). Both are Strict, with 32 steps/iterations, two retries, three patch files, 16,000 maximum output tokens, 80,000 context characters, 1,000,000 context window tokens, rules compaction, no graph backend, empty initial memory, and the same locked image per task. The intended model is `deepseek-flash`, matching prior experiments; the model environment must be checked again before paid execution. Four cells are planned, none launched.

The 20-task original frozen manifest is unchanged. The new development manifest identifies the two prior tasks (AnyIO #1391, Fsspec #2311) plus Trio #3261 and Fsspec #2456. The companion remaining-frozen manifest enumerates the other 16. These are membership records, not copies of private Evaluator content.
