"""Synthetic amounts and local callbacks only."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest

from onoda.errors import BudgetExceeded, CapabilityError, IntegrityError, SubmissionUncertain
from onoda.request_budget import FinalCharge, Request, RequestBudget, VerifiedBound

USD = 1_000_000


def attempt(number, run="a"):
    return Request(run, f"attempt-{number}", b"synthetic route and body")


class Synthetic:
    def __init__(self, maximum, actual):
        self.maximum = maximum
        self.actual = actual
        self.sent = []

    def verify_bound(self, request):
        if self.maximum is None:
            return None
        return VerifiedBound(request, "synthetic-" + request.attempt_id, self.maximum)

    def dispatch(self, request, bound):
        self.sent.append(request)
        assert bound.request == request
        return None if self.actual is None else FinalCharge(request, self.actual)


@pytest.fixture
def budget(tmp_path):
    return RequestBudget.create(tmp_path / "batch.db", run_micro_usd=USD, total_micro_usd=16 * USD)


@pytest.mark.parametrize("scope", ["run", "batch"])
def test_prevents_overshoot_and_allows_exact_limit(budget, scope):
    if scope == "batch":
        for n in range(15):
            budget.submit(attempt(n, f"r{n}"), Synthetic(USD, USD))
    budget.submit(attempt(15), Synthetic(USD, 990_000))
    run = "a" if scope == "run" else "b"
    too_much = Synthetic(20_000, 1)
    with pytest.raises(BudgetExceeded, match=scope):
        budget.submit(attempt(16, run), too_much)
    assert not too_much.sent
    exact = Synthetic(10_000, 10_000)
    assert budget.submit(attempt(17, run), exact).micro_usd == 10_000
    with pytest.raises(BudgetExceeded):
        RequestBudget(budget.path).submit(attempt(18, run), Synthetic(1, 1))


@pytest.mark.parametrize("maximum", [None, 0, -1, True, 0.2, "1", float("nan")])
def test_unverified_or_inexact_bound_never_sends(budget, maximum):
    authority = Synthetic(maximum, 1)
    with pytest.raises(CapabilityError):
        budget.submit(attempt(1), authority)
    assert not authority.sent


def test_bound_cannot_move_between_requests(budget):
    authority = Synthetic(1, 1)
    authority.verify_bound = lambda r: VerifiedBound(replace(r, envelope=b"other"), "proof", 1)
    with pytest.raises(CapabilityError):
        budget.submit(attempt(1), authority)
    assert not authority.sent


@pytest.mark.parametrize("actual", [None, -1, 1.0, True, USD + 1])
def test_unknown_or_broken_settlement_stops_batch(budget, actual):
    with pytest.raises((SubmissionUncertain, IntegrityError)):
        budget.submit(attempt(1), Synthetic(USD, actual))
    other = Synthetic(1, 1)
    with pytest.raises(SubmissionUncertain):
        RequestBudget(budget.path).submit(attempt(2, "b"), other)
    assert not other.sent


def test_interruption_after_commit_stops_batch(budget):
    authority = Synthetic(USD, 0)

    def interrupt(request, bound):
        with sqlite3.connect(budget.path) as db:
            assert db.execute("select reserved, charged from attempts").fetchall() == [(USD, None)]
        raise KeyboardInterrupt

    authority.dispatch = interrupt
    with pytest.raises(KeyboardInterrupt):
        budget.submit(attempt(1), authority)
    with pytest.raises(SubmissionUncertain):
        RequestBudget(budget.path).submit(attempt(2, "b"), Synthetic(1, 1))


def test_attempt_cannot_replay_after_settlement_or_reset_caps(budget):
    authority = Synthetic(USD, 0)
    budget.submit(attempt(1), authority)
    with pytest.raises(IntegrityError):
        RequestBudget(budget.path).submit(attempt(1), authority)
    assert len(authority.sent) == 1
    with pytest.raises(FileExistsError):
        RequestBudget.create(budget.path, run_micro_usd=2 * USD, total_micro_usd=32 * USD)


@pytest.mark.parametrize("scope", ["run", "batch"])
def test_concurrent_callers_share_reservations(budget, scope):
    if scope == "batch":
        for n in range(15):
            budget.submit(attempt(n, f"r{n}"), Synthetic(USD, USD))
    ready = Barrier(2, timeout=10)
    rejected = Event()

    class Racing(Synthetic):
        def verify_bound(self, request):
            ready.wait()
            return super().verify_bound(request)

        def dispatch(self, request, bound):
            assert rejected.wait(10)
            return super().dispatch(request, bound)

    authority = Racing(600_000, 1)

    def worker(i):
        request = attempt(i, "a" if scope == "run" else f"run-{i}")
        try:
            RequestBudget(budget.path).submit(request, authority)
        except BudgetExceeded as e:
            assert scope in str(e)
            rejected.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker, [16, 17]))
    assert len(authority.sent) == 1


def test_no_authority_is_closed_by_default(budget):
    with pytest.raises(CapabilityError, match="authority"):
        budget.submit(attempt(1))


@pytest.mark.parametrize("value", [0, -1, True, 1.2, 2**63])
def test_caps_reject_inexact_or_unrepresentable_values(tmp_path, value):
    path = tmp_path / "limits.db"
    for run, total in [(value, USD), (USD, value)]:
        with pytest.raises(CapabilityError):
            RequestBudget.create(path, run_micro_usd=run, total_micro_usd=total)
    assert not path.exists()


def test_mismatched_charge_cannot_release_funds(budget):
    authority = Synthetic(USD, 0)
    authority.dispatch = lambda request, bound: FinalCharge(attempt(99), 0)
    with pytest.raises(SubmissionUncertain):
        budget.submit(attempt(1), authority)
    with pytest.raises(SubmissionUncertain):
        budget.submit(attempt(2), Synthetic(1, 1))


def test_same_evidence_cannot_fund_a_different_attempt(budget):
    authority = Synthetic(USD, 0)
    authority.verify_bound = lambda request: VerifiedBound(request, "same-evidence", USD)
    budget.submit(attempt(1), authority)
    with pytest.raises(IntegrityError):
        budget.submit(attempt(2), authority)
    assert authority.sent == [attempt(1)]


def test_lost_process_keeps_full_reservation_across_both_limits(budget):
    import subprocess
    import sys

    for n in range(15):
        budget.submit(attempt(n, f"r{n}"), Synthetic(USD, USD))
    child = """
import os,sys
from pathlib import Path
from onoda.request_budget import Request,RequestBudget,VerifiedBound

class Crash:
    def verify_bound(self,request):
        return VerifiedBound(request,"synthetic-crash",990000)
    def dispatch(self,request,bound):
        os._exit(23)

RequestBudget(Path(sys.argv[1])).submit(Request("a","crash",b"synthetic"),Crash())
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(budget.path)], timeout=10, check=False
    )
    assert result.returncode == 23
    for i, run in enumerate(("a", "b"), 16):
        with pytest.raises(BudgetExceeded):
            RequestBudget(budget.path).submit(attempt(i, run), Synthetic(20_000, 1))


def test_missing_ledger_cannot_reset_batch(tmp_path):
    path = tmp_path / "missing.db"
    authority = Synthetic(USD, USD)
    with pytest.raises(sqlite3.OperationalError):
        RequestBudget(path).submit(attempt(1), authority)
    assert not path.exists() and not authority.sent


def test_unresolved_billing_stops_batch_while_writer_is_busy(budget):
    authority = Synthetic(USD, None)
    with sqlite3.connect(budget.path) as writer:

        def locked(request, bound):
            writer.execute("BEGIN IMMEDIATE")
            return None

        authority.dispatch = locked
        with pytest.raises(SubmissionUncertain):
            budget.submit(attempt(1), authority)

    other = Synthetic(1, 1)
    with pytest.raises(SubmissionUncertain):
        RequestBudget(budget.path).submit(attempt(2, "b"), other)
    assert not other.sent


def test_reopened_budget_settles_against_original_batch(tmp_path, budget, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    second = RequestBudget.create(other / "batch.db", run_micro_usd=USD, total_micro_usd=USD)
    second.submit(attempt(1), Synthetic(USD, USD))
    monkeypatch.chdir(tmp_path)
    reopened = RequestBudget(budget.path.relative_to(tmp_path))
    authority = Synthetic(USD, 0)

    def moved(request, bound):
        monkeypatch.chdir(other)
        return FinalCharge(request, 0)

    authority.dispatch = moved
    reopened.submit(attempt(1), authority)
    with pytest.raises(BudgetExceeded):
        second.submit(attempt(2), Synthetic(1, 1))
    budget.submit(attempt(2), Synthetic(USD, USD))


def test_stop_before_reservation_returns_prevents_dispatch(budget, monkeypatch):
    reserve = RequestBudget._reserve

    def stop_after_commit(self, request, bound):
        reserve(self, request, bound)
        RequestBudget(self.path)._stop()

    monkeypatch.setattr(RequestBudget, "_reserve", stop_after_commit)
    authority = Synthetic(USD, 0)
    with pytest.raises(SubmissionUncertain):
        budget.submit(attempt(1), authority)
    assert not authority.sent


def test_missing_ledger_cannot_be_recreated_under_active_marker(budget):
    budget.submit(attempt(1), Synthetic(USD, USD))
    budget.path.unlink()
    with pytest.raises(FileExistsError):
        RequestBudget.create(budget.path, run_micro_usd=USD, total_micro_usd=16 * USD)
    assert not budget.path.exists()
    later = Synthetic(1, 1)
    with pytest.raises(sqlite3.OperationalError):
        RequestBudget(budget.path).submit(attempt(2), later)
    assert not later.sent
