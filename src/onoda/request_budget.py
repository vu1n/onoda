"""Offline admission contract. No live provider implements BillingAuthority."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from onoda.canonical import sha256_digest
from onoda.errors import BudgetExceeded, CapabilityError, IntegrityError, SubmissionUncertain
from onoda.store import check_safe_id


@dataclass(frozen=True)
class Request:
    """One attempt. Envelope includes the route, model, limits and exact payload."""

    run_id: str
    attempt_id: str
    envelope: bytes


@dataclass(frozen=True)
class VerifiedBound:
    request: Request
    evidence_id: str
    micro_usd: int


@dataclass(frozen=True)
class FinalCharge:
    request: Request
    micro_usd: int


class BillingAuthority(Protocol):
    """Trusted host boundary. Never derive either amount from a model or catalog."""

    def verify_bound(self, request: Request) -> VerifiedBound | None:
        """Without billing, guarantee all charges through completion, rounded up, or refuse."""
        ...

    def dispatch(self, request: Request, bound: VerifiedBound) -> FinalCharge | None:
        """Send exactly once under this guarantee. Return verified final billing or None."""
        ...


def _amount(value: int, *, allow_zero: bool = False) -> bool:
    return type(value) is int and (0 if allow_zero else 1) <= value < 2**63


@dataclass(frozen=True)
class RequestBudget:
    """One private database per batch, shared by every local dispatcher.

    The host owns run identities and supplies the trusted authority. A quote
    must remain binding across reservation and dispatch, including retries.
    """

    path: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", self.path.resolve())

    @classmethod
    def create(cls, path: Path, *, run_micro_usd: int, total_micro_usd: int) -> "RequestBudget":
        if not _amount(run_micro_usd) or not _amount(total_micro_usd):
            raise CapabilityError("caps must be positive integer microdollars")
        budget = cls(path)
        if budget._active.exists():
            raise FileExistsError(f"batch marker already exists: {budget._active}")
        budget.path.touch(exist_ok=False, mode=0o600)
        budget._active.touch(exist_ok=False, mode=0o600)
        with budget._transaction() as db:
            db.execute("CREATE TABLE caps (per_run INTEGER NOT NULL, total INTEGER NOT NULL)")
            db.execute("INSERT INTO caps VALUES (?, ?)", (run_micro_usd, total_micro_usd))
            db.execute(
                """CREATE TABLE attempts (
                    attempt_id TEXT PRIMARY KEY NOT NULL,
                    run_id TEXT NOT NULL,
                    evidence_id TEXT UNIQUE NOT NULL,
                    envelope_digest TEXT NOT NULL,
                    reserved INTEGER NOT NULL,
                    charged INTEGER
                )"""
            )
        return budget

    @property
    def _active(self) -> Path:
        return self.path.with_name(self.path.name + ".active")

    def _require_active(self) -> None:
        if not self._active.is_file():
            raise SubmissionUncertain("batch stopped by unresolved billing")

    def _stop(self) -> None:
        # A competing SQLite writer must not prevent a terminal billing stop.
        marker = self._active
        marker.unlink(missing_ok=True)
        directory = os.open(marker.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # Reopening a missing ledger must never silently create a fresh allowance.
        uri = self.path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _reserve(self, request: Request, bound: VerifiedBound) -> None:
        # Serialize the two cap checks and the hold across processes, not just threads.
        with self._transaction() as db:
            self._require_active()
            per_run, total = db.execute("SELECT per_run, total FROM caps").fetchone()
            run_used, batch_used = db.execute(
                """SELECT COALESCE(SUM(COALESCE(charged, reserved)) FILTER (WHERE run_id=?), 0),
                          COALESCE(SUM(COALESCE(charged, reserved)), 0)
                   FROM attempts""",
                (request.run_id,),
            ).fetchone()
            if run_used + bound.micro_usd > per_run:
                raise BudgetExceeded(f"run {request.run_id}: insufficient remaining allowance")
            if batch_used + bound.micro_usd > total:
                raise BudgetExceeded("batch: insufficient remaining allowance")
            try:
                db.execute(
                    """INSERT INTO attempts
                       (attempt_id, run_id, evidence_id, envelope_digest, reserved)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        request.attempt_id,
                        request.run_id,
                        bound.evidence_id,
                        sha256_digest(request.envelope),
                        bound.micro_usd,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise IntegrityError("attempt or bound evidence already reserved") from exc

    def submit(self, request: Request, authority: BillingAuthority | None = None) -> FinalCharge:
        if authority is None:
            raise CapabilityError("no verified billing authority available")
        check_safe_id(request.run_id, "run id")
        check_safe_id(request.attempt_id, "attempt id")
        if type(request.envelope) is not bytes or not request.envelope:
            raise CapabilityError("expected a nonempty immutable request envelope")
        bound = authority.verify_bound(request)
        if (
            not isinstance(bound, VerifiedBound)
            or bound.request != request
            or not isinstance(bound.evidence_id, str)
            or not bound.evidence_id.strip()
            or not _amount(bound.micro_usd)
        ):
            raise CapabilityError("no verified positive upper bound for this exact request")
        self._reserve(request, bound)
        # SQLite readers can delay the commit while another dispatcher stops the batch.
        self._require_active()
        try:
            charge = authority.dispatch(request, bound)
            if (
                not isinstance(charge, FinalCharge)
                or charge.request != request
                or not _amount(charge.micro_usd, allow_zero=True)
            ):
                raise SubmissionUncertain("missing or invalid final billing for this request")
            if charge.micro_usd > bound.micro_usd:
                raise IntegrityError("final billing exceeds the guaranteed upper bound")
            with self._transaction() as db:
                db.execute(
                    "UPDATE attempts SET charged=? WHERE attempt_id=?",
                    (charge.micro_usd, request.attempt_id),
                )
        except BaseException:
            self._stop()
            raise
        return charge
