# Onoda field note 02

Open onoda-note.html offline and select any pair, or read the one-page PDF. The summary covers development runs only. No holdout, frontier comparison or independent domain review is included.

Run `python3 verify.py` with Python 3.11+ to check the frozen CSV digest and recompute the results. Each row is one scheduled run. Pair on limit, case_id and repeat. M0 received harness memory. M1 also received project procedures. Each job allowance counts cache hits. Estimated model charges exclude local solver costs. Repeated states are correlated. The public table supports the arithmetic. Regrading requires private evidence.

## Frozen design

Runner e3744cdecc5f36c2afcbeb0d5c485dc6ada759c5, DeepSeek V4 Flash via OpenRouter, four alternating paired repeats per molecule at 8 jobs followed by 24. Each batch used the same memory-gap runner with only the spec constructor changed to `MemoryGapSpec(experiment_id=f"questdb-job-limits-02-j{n}", max_executions=n)`. The screen required complete pairs, an overall accuracy gain, no molecule regression, no increase in runs without claims and zero false successes or audit false accepts. Every run finished. All runs submitted claims.

| Limit | M0 correct | M1 correct | M0 jobs | M1 jobs | M0 solver s | M1 solver s | Decision |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 8 | 13 | 11 | 44 | 61 | 3652 | 4303 | Hold |
| 24 | 16 | 24 | 73 | 86 | 4730 | 6775 | Screen passed |

## Provenance

With the private snapshot, run `python3 verify.py /path/to/snapshot/source > rebuilt.csv` and `cmp cells.csv rebuilt.csv`. The verifier checks both report digests before projecting the run fields. The private inventory SHA-256 is `d3b9fd14f3709d8f9dafe22ca0eaaba24969a97e22412532205d081f4c10394a`. It covers 29,475 files including the local runner copies and raw stores. External dependencies are excluded.

To build from the repository source, copy this issue directory to a clean temporary directory. Set NOTE_FONTS to a local @fontsource directory with archivo, source-serif-4 and ibm-plex-mono. Set NODE_PATH to the node_modules directory containing Playwright and install its Chromium browser. Run `python3 make.py` and `node render.cjs` there.

## Interactive edition

Try the grading controls with illustrative values, compare all 16 observed pairs, and switch between molecules to see how total solver time changes. The optional leave-one-pair-out view is a post hoc sensitivity check. It leaves both official decisions unchanged. The printable version remains a one-page summary.

The project document includes a route previously used for ketene. This matters when interpreting the four ketene wins at 24 jobs. Check the frozen document in experiments/questdb/memory/memory-project.md and the shared instructions in experiments/questdb/ladder-from-paper.md. The next experiment should separate molecule familiarity from general guidance.
