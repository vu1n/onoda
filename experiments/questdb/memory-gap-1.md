# QUESTDB memory-gap-1: frozen pre-registration

Experiment id: `questdb-memory-gap-1`. Research question: Does procedural memory
(`memory-project@7`) close part of the open-model gap against harness-only memory
(`memory-harness@1`) on QUESTDB vertical transition energies?

## Fixed inputs and split

| Input | SHA-256 |
|---|---|
| `experiments/questdb/memory/memory-harness.md` | `sha256:23635641ad5820bb06eb2fb7e8975e90354a1f7b8a2a13497c5f53cc102eba46` |
| `experiments/questdb/memory/memory-project.md` | `sha256:a47b1f737c613ad8ac0ecfac02c31e116caa164e0675a96fe5817e3011a3e1e1` |
| `experiments/questdb/ladder-from-paper.md` | `sha256:69c672ac6836b4e13115235342055cab012fa459f759559460ce49e7f6c68e61` |

Dev screening: `questdb-ketene` (7 states) and `questdb-thioacetone` (7), four
paired repeats `r1..r4`: 56 slots per arm. Arm order alternates by molecule and
repeat. Every run has an isolated store and ORCA cache under `runs/<run_id>/`.

Holdout, frozen until candidate freeze and gate pass: `questdb-acetone` (7),
`questdb-formamide` (6), `questdb-methylenecyclopropene` (6), and
`questdb-cyclopropenone` (11): 30 states per repeat. Holdout cannot be pooled
with dev. The #47 S1 comparison used 56 slots and #52 hill climb used 46 slots
(ketene, thioacetone, acetaldehyde, diazomethane × 2). Neither is pooled with
this experiment.

## Arms and caps

All arms use the S1 paper ladder, v4 grader and its 0.3 eV tolerance,
`REPORT_REMINDER=1`, `MAX_EXECUTIONS=24`, `MAX_WALL_SECONDS=1800`,
`MAX_REQUESTS=200`, `TIMEOUT=7200`, `PARALLEL=4` ceiling. `MAX_COST_USD` and
`TOTAL_BUDGET_USD` must be supplied explicitly; there is no spend default.

- `M0`: `deepseek/deepseek-v4-flash` through `openrouter`, only `memory-harness@1`.
- `M1`: same model, `memory-harness@1` plus `memory-project@7`.
- `F1`: `anthropic/claude-opus-5.5:high`, with M1 memory on the exact same
  56-slot dev split, only after M1 screening passes and explicit authorization.
  The initial runner schedules M0/M1 only. Frontier execution requires a
  separate authorization and frozen execution plan.

The open model uses `CREDENTIAL_ENV=OPENROUTER_API_KEY`.

## Stop and interpretation

Stop immediately on any false-success claim, any `onoda vte audit`
`false_accepts > 0`, cumulative spend above `TOTAL_BUDGET_USD`, or any
holdout access before candidate freeze. A missing run breaks the paired design
and blocks promotion. Screening passes only if M1 has more accurate states
than M0, neither dev molecule worsens, false successes and false accepts are
zero, and M1 has no increase in runs without a claim. Synthetic runs cannot
pass. Freeze the candidate before holdout. Follow the repository's stricter
promotion rules. Independent domain review is required before scientific
claims; the harness never authorizes them.

Report accurate states, identity coverage, abstentions, all ORCA jobs including
failed and rejected jobs, spend per accurate state, solver and run wall time,
per-molecule ranges and paired repeat deltas. Unknown cost stays unknown.

## Commands

Offline plan and analysis (no solver, model, or live room write):

```sh
.venv/bin/python experiments/questdb/run_memory_gap.py --plan
.venv/bin/python experiments/questdb/run_memory_gap.py --analyze /tmp/questdb-memory-gap-1
```

Authorized live M0/M1 screening only (all caps and credentials explicit):

```sh
.venv/bin/python experiments/questdb/run_memory_gap.py --execute \
  --enable-live-execution --provider openrouter --model deepseek/deepseek-v4-flash \
  --credential-env OPENROUTER_API_KEY --max-requests 200 \
  --max-cost-usd 1.00 --total-budget-usd 56.00 \
  --parallel 4 \
  --out-dir /tmp/questdb-memory-gap-1 \
  --orca-binary "$HOME/code/onoda/orca-6.1.1/orca" \
  --mpi-home "$HOME/code/onoda/orca-openmpi"
```

The numeric spend caps above are an invocation example, not an approved budget.
