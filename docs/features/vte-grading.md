---
id: vte-grading
paths:
  - "src/onoda/study_ledger.py"
  - "tests/test_study_ledger.py"
  - "src/onoda/adapters/pi/vte_diagnostics.py"
  - "src/onoda/science/vte.py"
  - "src/onoda/adapters/pi/vte.py"
  - "src/onoda/adapters/pi/vte_contract.py"
  - "src/onoda/adapters/pi/vte_audit.py"
  - "src/onoda/adapters/pi/vte_review.py"
  - "src/onoda/adapters/pi/vte_experiment.py"
  - "src/onoda/huddles.py"
  - "src/onoda/adapters/pi/run.py"
  - "src/onoda/adapters/pi/ingest.py"
  - "pi/extensions/onoda-task.ts"
  - "cases-dev/questdb/**"
  - "experiments/questdb/run.sh"
  - "experiments/questdb/run_memory_gap.py"
  - "src/onoda/cli.py"
entry:
  - "src/onoda/study_ledger.py:StudyLedger"
  - "src/onoda/adapters/pi/vte_diagnostics.py:trace_host_clock"
  - "src/onoda/adapters/pi/vte.py:evaluate_vte_claims"
  - "src/onoda/adapters/pi/vte.py:vte_report"
  - "src/onoda/adapters/pi/vte_audit.py"
  - "src/onoda/adapters/pi/vte_review.py:reanalyze_vte_run"
  - "src/onoda/huddles.py:build_review_packet"
  - "src/onoda/huddles.py:build_wade_outcomes_export"
  - "src/onoda/adapters/pi/vte_experiment.py:aggregate_memory_gap_experiment"
tests:
  - "tests/test_study_ledger.py"
  - "tests/test_vte_diagnostics.py"
  - "tests/test_pi_vte_grading.py"
  - "tests/test_pi_vte_end_to_end.py"
  - "tests/test_vte_grader_audit.py"
  - "tests/test_vte_contract.py"
  - "tests/test_pi_vte_faults.py"
  - "tests/test_vte_huddles_loop.py"
  - "tests/test_vte_experiment.py"
---

# VTE claims, identity grading and reports

An agent gets structure and target counts, submits jobs and reports VTE states with cited
job ids. A separate evaluator matches printed identities to protected reference rows and
reports coverage, accuracy, error and process metrics per arm. A mutation audit measures
what the grader still credits when real claims are deliberately made wrong.

## Sub-features

- Agent-only task bundles without reference energies or characters.
- Single-cited-job support, spin/irrep/character identity and SC-NEVPT2 accuracy tolerance.
- Per-arm jobs, executions, failed share, requests and cross-run accurate-count ranges.
- Separate faulted/control arms and known-wrong claim mutation audit.

## How to get to it (user POV)

Use `onoda pi run-vte <case>`, `onoda pi evaluate-vte <run>` with a separate evaluator store,
then `onoda vte report`. `onoda vte audit` uses a throwaway store to mutate claims. The CLI
end-to-end test assembles these inputs offline; the experiment runner is the live counterpart.

## Driving it with pytest

| Action | Exact command | Observable result |
|---|---|---|
| Submit and grade a claim, then report it | `uv run pytest tests/test_pi_vte_end_to_end.py::test_cli_run_evaluate_report` | JSON includes identity-based grade and per-arm report from a scripted run. |
| Challenge state identity, units, missing irreps and process denominators | `uv run pytest tests/test_pi_vte_grading.py tests/test_vte_contract.py` | Unsupported claims gain no identity credit; absent evidence and zero/old accuracy denominators stay unresolved. |
| Audit known-wrong claims and injected output | `uv run pytest tests/test_vte_grader_audit.py tests/test_pi_vte_faults.py` | Audit counts surviving mutations and the report keeps injected/no-trigger runs apart from clean arms. |
| Reconcile synthetic host work and launch exits | `uv run pytest tests/test_vte_diagnostics.py` | Synthetic suspend intervals remain distinct from UTC clock changes. A failed Pi launch retains private timing evidence and host-only failures stay outside agent receipts. |

## Gotchas

- A claim counts only when its one cited job printed it; no cross-job differences or matching
  by energy order. Printed irreps matter. See [grading contract](../decisions/vte-grading-contract.md).
- The 0.3 eV tolerance judges an already identified row; it never identifies a state. Its
  historical draft status and owner rationale are retained in [tolerance context](../decisions/vte-energy-tolerance.md).
- Process metrics are descriptive, not promotion gates. One run cannot measure stability;
  older evaluations without accuracy make relevant aggregates unresolved.
- `label_swap` and `other_job_coincident` (another converged, symmetry-printed job in the same
  run that independently printed the exact claimed state) are measured separately by the
  mutation audit, not counted as non-supporting `other_job` false accepts. Coverage alone is
  not accuracy, and equal accurate counts can hide different states.

- The memory-gap experiment keeps the 56-slot paired dev design separate from the
  #52 hill climb and blocks holdout until candidate freeze. Its offline Huddles/Wade
  handoff includes no reference bytes; dev analysis reads only dev references.
  Unknown spend suppresses ranking. A complete paired design requires every run's
  finalized checkpoint, settled spool, and run summary without timeout or provider
  error. Parallel live execution reserves the full cap for every in-flight run;
  stop conditions settle active runs before ending the batch.
- Memory-gap live runs use Pi variant `S1` for every arm. The run id and task's pinned
  `doc:` inputs distinguish M0 from M1/F1; live tasks cannot carry extra documents.
  Synthetic fixture tasks omit those docs, or validate only `doc:memory-*` inputs.
  Split isolation runs before evaluator reference access. Live runs require pinned ladder and
  memory inputs plus frozen caps and model; synthetic tasks with memory inputs still obey arm
  isolation. Sum abstentions per run and round Pi spend upward to whole microdollars.
- Each live memory-gap cell writes private `host-clock.jsonl` around `run-vte`,
  including failed launches. Match Pi session timestamps to `utc_ns` (Unix epoch)
  and compare `monotonic_ns` within this host only. The trace samples at start,
  about once per awake second and at end. A missing end leaves a partial trace.
  `suspend_estimate_ns` measures cumulative elapsed minus awake clock deltas
  on macOS and Linux. Unsupported clock pairs yield null. The reads are sequential,
  so small signed differences can be sampling noise. Large jumps bracket possible
  sleep intervals without identifying the cause of provider errors. UTC clock
  adjustments do not enter the estimate. No raw messages or credentials go into
  this file. It never affects scores, retries, promotion or handoff contents.
- New memory-gap cells write private `diagnostics.json` beside telemetry. The four
  monotonic phase durations partition the measured cell wall time before diagnostics.
  Pi wait and broker shutdown are inside `run_vte`. The frozen report's `timed_out`
  also covers incomplete summaries. Use `launch.exit_kind` for process attribution.
  Legacy records lack this evidence. Analysis never backfills it.
- Receipt counts include cache hits. Host executions exclude hits and refusals and
  include unspooled work. Host failures include parser failures. A completed unspooled
  job with missing or mismatched host output stays unclassified. Host-only logs never
  enter the agent store or the handoff. Diagnostics do not affect grading or screening.
- For unclassified host-only logs, `host_unclassified_reasons` distinguishes an invalid job id,
  refused or unavailable bytes, and a digest mismatch. Store integrity failures still abort.


## Offline study ledger

Use a private SQLite file and a separately recorded digest of the exact report bytes.

```sh
uv run python -m onoda.study_ledger ledger.db memory-gap-report.json --digest "sha256:$HEX"
```

Repeat with `--status` to inspect delivered receipts. To simulate partial delivery, call
`StudyLedger(database, raw_report_bytes, expected_digest).replay(receipts)` with any
subset of the instance's `.receipts`. Reopen with the same inputs after a restart.
Each transaction verifies stored and incoming receipts against the pinned report.
Conflicts or foreign receipts roll back the entire delivery. Duplicate receipts are inert.

Only original attempts on the frozen M0/M1 development schedule are supported. Both
roles are reconstructed from the same report. Reviewed counts measure receipt coverage.
A report pin identifies bytes and does not authenticate their origin. Retain the original
report for replay. The database stores identifiers and digests only. Reported cost can
include estimates and stays null until all reported runs have priced worker receipts.
Even a complete replay cannot authorize dispatch, screening, promotion or scientific claims.
