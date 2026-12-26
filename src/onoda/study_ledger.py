"""Offline receipt replay for memory-gap dev reports. Neither role is an independent review."""

import argparse
import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict, astuple, dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, NonNegativeInt

from onoda.adapters.pi.vte_experiment import EXPERIMENT_SCHEMA, MemoryGapSpec, build_paired_schedule
from onoda.canonical import canonical_bytes, digest_of, sha256_digest
from onoda.errors import OnodaError, ReplayMismatch
from onoda.huddles import usd_to_microdollars

_SPEC = MemoryGapSpec()
_CELLS = {cell.run_id: cell for cell in build_paired_schedule(_SPEC)}


class _Run(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    run_id: str
    arm: str
    case_id: str
    repeat: int
    rerun_of: None
    synthetic: bool
    completed: bool
    timed_out: bool
    provider_error: bool
    cost_basis: Literal["billed", "estimated", "unpriced"]
    cost_usd: str | None
    false_success_claims: NonNegativeInt
    audit_false_accepts: NonNegativeInt


@dataclass(frozen=True)
class Receipt:
    batch: str
    run_id: str
    role: Literal["worker", "reviewer"]
    payload_digest: str


@dataclass(frozen=True)
class Projection:
    batch: str
    synthetic: bool
    receipts_digest: str
    received: int
    expected: int
    reviewed: int
    completed: int
    pairs: int
    false_success_claims: int
    audit_false_accepts: int
    reported_microdollars: int | None
    status: Literal["awaiting_receipts", "rejected", "requires_independent_review"]


class StudyLedger:
    """One pinned report per view. A cell can have only its original attempt."""

    def __init__(self, database: Path, raw: bytes, expected_digest: str):
        if sha256_digest(raw) != expected_digest:
            raise ReplayMismatch("memory-gap report digest mismatch")
        self.database = database
        self.batch = expected_digest
        try:
            data = json.loads(raw)
            self.synthetic = data["synthetic"]
            self.stopped = data["stop_decision"]["stopped"]
            if (
                data["schema"] != EXPERIMENT_SCHEMA
                or data["experiment_id"] != _SPEC.experiment_id
                or canonical_bytes(data["spec"]) != canonical_bytes(_SPEC.to_dict())
                or type(self.synthetic) is not bool
                or type(self.stopped) is not bool
                or not isinstance(data["runs"], list)
                or not 1 <= len(data["runs"]) <= len(_CELLS)
            ):
                raise ReplayMismatch("expected frozen memory-gap dev report")
            rows = [_Run.model_validate(row) for row in data["runs"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise ReplayMismatch("invalid memory-gap report") from exc
        self._runs = {row.run_id: row for row in rows}
        if len(self._runs) != len(rows) or any(row.synthetic for row in rows) != self.synthetic:
            raise ReplayMismatch("duplicate run or inconsistent synthetic label")
        receipts = []
        self._costs: dict[str, int | None] = {}
        for row in rows:
            c = _CELLS.get(row.run_id)
            if (
                not c
                or (row.arm, row.case_id, row.repeat) != (c.arm, c.case_id, c.repeat)
                or (row.completed and (row.timed_out or row.provider_error))
                or (row.cost_usd is None) != (row.cost_basis == "unpriced")
            ):
                raise ReplayMismatch(f"invalid dev cell {row.run_id}")
            self._costs[row.run_id] = usd_to_microdollars(row.cost_usd)
            worker = digest_of(
                [row.completed, row.timed_out, row.provider_error, row.cost_basis, row.cost_usd]
            )
            review = digest_of([row.false_success_claims, row.audit_false_accepts])
            receipts.extend(
                (
                    Receipt(self.batch, row.run_id, "worker", worker),
                    Receipt(self.batch, row.run_id, "reviewer", review),
                )
            )
        self._receipts = tuple(receipts)

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        return self._receipts

    def replay(self, incoming: Iterable[Receipt]) -> Projection:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS study_receipts (
                batch TEXT, run_id TEXT, role TEXT, payload_digest TEXT NOT NULL,
                PRIMARY KEY(batch, run_id, role)) WITHOUT ROWID""")
            stored = db.execute(
                "SELECT batch, run_id, role, payload_digest FROM study_receipts WHERE batch=?",
                (self.batch,),
            )
            seen = {Receipt(*row) for row in stored}
            if not seen.issubset(self.receipts):
                raise ReplayMismatch(f"stored receipt conflicts with {self.batch}")
            for receipt in incoming:
                if receipt not in self.receipts:
                    raise ReplayMismatch(f"foreign or conflicting receipt for {self.batch}")
                if receipt not in seen:
                    db.execute("INSERT INTO study_receipts VALUES (?,?,?,?)", astuple(receipt))
                    seen.add(receipt)
            return self._project(seen)

    def _project(self, seen: set[Receipt]) -> Projection:
        workers = {r.run_id for r in seen if r.role == "worker"}
        reviews = {r.run_id for r in seen if r.role == "reviewer"}
        reviewed = workers & reviews
        completed = [self._runs[k] for k in reviewed if self._runs[k].completed]
        by_arm = [{(r.case_id, r.repeat) for r in completed if r.arm == arm} for arm in _SPEC.arms]
        pairs = len(set.intersection(*by_arm))
        false = sum(self._runs[k].false_success_claims for k in reviews)
        audit = sum(self._runs[k].audit_false_accepts for k in reviews)
        priced = [cost for cost in self._costs.values() if cost is not None]
        status = "requires_independent_review"
        if len(seen) != len(self.receipts):
            status = "awaiting_receipts"
        elif self.stopped or false or audit or len(completed) != len(_CELLS):
            status = "rejected"
        return Projection(
            self.batch,
            self.synthetic,
            digest_of(sorted(astuple(r) for r in seen)),
            len(seen),
            len(self.receipts),
            len(reviewed),
            len(completed),
            pairs,
            false,
            audit,
            sum(priced) if len(workers) == len(priced) == len(self._runs) else None,
            status,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--digest", required=True, help="sha256:<hex> of original report bytes")
    parser.add_argument("--status", action="store_true", help="project without delivering receipts")
    args = parser.parse_args()
    try:
        ledger = StudyLedger(args.database, args.report.read_bytes(), args.digest)
        result = ledger.replay([] if args.status else ledger.receipts)
        print(canonical_bytes(asdict(result)).decode())
    except (OSError, OnodaError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
