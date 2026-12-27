"""Validate the frozen cell table and recompute the paired development comparisons."""

import csv
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path

REPORTS = {
    8: "85cc6fd5a057b2c56a9ba22735793c8a09a9cf0e254ab46477e49c43bbb8b98e",
    24: "e8d0bdfee679f5f6f0edddd8a6b5d9ed3dce1a360318bc303468f68107a89dd1",
}
FIELDS = (
    "run_id",
    "arm",
    "case_id",
    "repeat",
    "accurate_states",
    "total_slots",
    "jobs_total",
    "solver_wall_seconds",
    "cost_usd",
    "false_success_claims",
    "audit_false_accepts",
    "runs_without_claim",
)
TABLE = Path(__file__).with_name("cells.csv")
TABLE_DIGEST = "fda03f9a366e273ac6b50555085df12bc90a4fe165635fc42f3e6b971f67b950"


def extract(root: Path):
    for limit, digest in REPORTS.items():
        raw = (root / str(limit) / "live/memory-gap-report.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"Unexpected report at {limit} jobs")
        report = json.loads(raw)
        if report["spec"]["max_executions"] != limit:
            raise ValueError("Job allowance differs from protocol")
        for run in report["runs"]:
            if not run["completed"] or run["synthetic"] or run["rerun_of"] is not None:
                raise ValueError(run["run_id"])
            yield {"limit": limit, **{k: run[k] for k in FIELDS}}


def comparisons():
    if hashlib.sha256(TABLE.read_bytes()).hexdigest() != TABLE_DIGEST:
        raise ValueError("Cell table differs from frozen projection")
    with TABLE.open() as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != 32:
        raise ValueError("Expected 32 cells")
    for limit in REPORTS:
        for molecule in ("ketene", "thioacetone"):
            pairs = []
            for arm in ("M0", "M1"):
                group = sorted(
                    (
                        r
                        for r in rows
                        if int(r["limit"]) == limit
                        and r["arm"] == arm
                        and r["case_id"] == "questdb-" + molecule
                    ),
                    key=lambda r: r["repeat"],
                )
                if [int(r["repeat"]) for r in group] != [1, 2, 3, 4]:
                    raise ValueError("Incomplete design")
                scores = [int(r["accurate_states"]) for r in group]
                pairs.append(scores)
                print(
                    limit,
                    molecule,
                    arm,
                    sum(scores),
                    {
                        k: sum(int(r[k]) for r in group)
                        for k in (
                            "jobs_total",
                            "solver_wall_seconds",
                            "false_success_claims",
                            "audit_false_accepts",
                            "runs_without_claim",
                        )
                    },
                )
            print("Paired differences", [z - a for a, z in zip(*pairs, strict=True)])
    print("Estimated USD", sum(Decimal(r["cost_usd"]) for r in rows))
    return rows


if __name__ == "__main__":
    if len(sys.argv) == 2:
        writer = csv.DictWriter(sys.stdout, fieldnames=["limit", *FIELDS], lineterminator="\n")
        writer.writeheader()
        writer.writerows(extract(Path(sys.argv[1])))
    elif len(sys.argv) == 1:
        comparisons()
    else:
        raise SystemExit("Usage: python verify.py [snapshot-directory]")
