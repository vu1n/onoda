---
id: vte-claim-review
paths:
  - "src/onoda/adapters/pi/claim_review.py"
entry:
  - "src/onoda/adapters/pi/claim_review.py:review_claim"
tests:
  - "tests/test_claim_review.py"
---

# VTE claim review

## Sub-features

Compare each submitted energy with the cited job's printed SC-NEVPT2 transitions.
Advice stays offline and has no effect on the run, grade, cost or promotion.

## How to get to it (user POV)

Given an existing worker store and run id, use both inputs from the same run.

```python
from onoda.adapters.pi.claim_review import review_claim
from onoda.adapters.pi.ingest import run_vte_claim
from onoda.adapters.pi.vte import _vte_jobs

advice = review_claim(run_vte_claim(store, run_id), _vte_jobs(store, run_id))
```

## Driving it with pytest

`uv run pytest tests/test_claim_review.py` checks exact decimals, independent jobs,
cache hits, synthetic mutations and incomplete evidence.

## Gotchas

- No states yields empty advice. A match only establishes an exact printed energy
  for the claimed spin and irrep. Character and scientific accuracy remain unchecked.
- A mismatch requires comparable rows. An implicit zero for the lowest root cannot
  supply a printed transition. An explicitly printed zero can match.
- Missing jobs, inconsistent provenance, stand-ins, damaged listings and absent
  comparable transitions are inconclusive. Store integrity errors still propagate.
- An unresolved LOWEST ROOT diagnostic on a normally terminated job gives
  `wrong_reference_root`. Its `warning` suggests a calculation referenced to
  ROOT 0, MULT 1 or abstention. A triplet target is valid when measured from the
  singlet ground state. The advisory stays inconclusive and never changes a grade.
