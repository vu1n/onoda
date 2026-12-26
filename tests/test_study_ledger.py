import sqlite3
from dataclasses import replace

import pytest

from onoda.adapters.pi.vte_experiment import EXPERIMENT_SCHEMA, MemoryGapSpec, build_paired_schedule
from onoda.canonical import canonical_bytes, sha256_digest
from onoda.errors import ReplayMismatch
from onoda.study_ledger import StudyLedger


def report():
    spec = MemoryGapSpec()
    return dict(
        schema=EXPERIMENT_SCHEMA,
        experiment_id=spec.experiment_id,
        spec=spec.to_dict(),
        synthetic=True,
        stop_decision={"stopped": False},
        runs=[
            dict(
                run_id=c.run_id,
                arm=c.arm,
                case_id=c.case_id,
                repeat=c.repeat,
                rerun_of=None,
                synthetic=True,
                completed=True,
                timed_out=False,
                provider_error=False,
                cost_basis="estimated",
                cost_usd="0.000003",
                false_success_claims=0,
                audit_false_accepts=0,
            )
            for c in build_paired_schedule(spec)
        ],
    )


def ledger(tmp_path, data):
    raw = canonical_bytes(data)
    return StudyLedger(tmp_path / "ledger.db", raw, sha256_digest(raw))


def test_out_of_order_restart_and_duplicate(tmp_path):
    source = report()
    a = ledger(tmp_path, source)
    worker, reviewer, *rest = a.receipts
    first = a.replay([reviewer, reviewer])
    assert first.received == 1
    assert first.reviewed == first.completed == 0
    assert first.reported_microdollars is None
    assert first.status == "awaiting_receipts"
    b = ledger(tmp_path, source)
    assert b.replay([]) == first
    result = b.replay([*reversed(rest), worker])
    assert a.replay(a.receipts) == result
    assert result.received == result.expected == 32
    assert result.reviewed == result.completed == 16
    assert result.pairs == 8
    assert result.reported_microdollars == 48
    assert result.synthetic and result.status == "requires_independent_review"


def test_same_ids_different_batches_and_atomic_rejection(tmp_path):
    a = ledger(tmp_path, report())
    changed = report()
    changed["runs"][0]["false_success_claims"] = 1
    b = ledger(tmp_path, changed)
    rejected = b.replay(b.receipts)
    assert rejected.status == "rejected" and rejected.false_success_claims == 1
    x, y, *_ = a.receipts
    for bad in (
        b.receipts[0],
        replace(y, payload_digest=x.payload_digest),
        replace(x, run_id="F1"),
    ):
        with pytest.raises(ReplayMismatch):
            a.replay([x, y, bad])
        assert a.replay([]).received == 0
    assert b.replay([]) == rejected


def test_tampered_database_refused(tmp_path):
    a = ledger(tmp_path, report())
    a.replay(a.receipts)
    with sqlite3.connect(tmp_path / "ledger.db") as db:
        db.execute("UPDATE study_receipts SET payload_digest='bad'")
    with pytest.raises(ReplayMismatch):
        a.replay(a.receipts)


@pytest.mark.parametrize(
    "change",
    [
        {"completed": False, "timed_out": True},
        {"completed": False, "provider_error": True},
        {"audit_false_accepts": 1},
    ],
)
def test_run_blockers(tmp_path, change):
    data = report()
    data["runs"][0].update(change)
    a = ledger(tmp_path, data)
    result = a.replay(a.receipts)
    assert result.status == "rejected"
    assert result.pairs == (8 if "audit_false_accepts" in change else 7)


def test_missing_partner_unpriced(tmp_path):
    data = report()
    data["runs"].pop()
    data["runs"][0].update(cost_usd=None, cost_basis="unpriced")
    a = ledger(tmp_path, data)
    result = a.replay(a.receipts)
    assert result.status == "rejected" and result.pairs == 7
    assert result.reported_microdollars is None


def test_stop_survives_replay(tmp_path):
    data = report()
    data["stop_decision"]["stopped"] = True
    a = ledger(tmp_path, data)
    assert a.replay(a.receipts).status == "rejected"


def test_exact_pin(tmp_path):
    raw = canonical_bytes(report())
    with pytest.raises(ReplayMismatch):
        StudyLedger(tmp_path / "ledger.db", raw + b" ", sha256_digest(raw))
    assert not (tmp_path / "ledger.db").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"arm": "F1"},
        {"case_id": "other"},
        {"repeat": True},
        {"rerun_of": "previous"},
        {"completed": 1},
        {"timed_out": True},
        {"cost_usd": None},
        {"audit_false_accepts": -1},
    ],
)
def test_invalid_run(tmp_path, change):
    data = report()
    data["runs"][0].update(change)
    with pytest.raises(ReplayMismatch):
        ledger(tmp_path, data)


def test_duplicate_run(tmp_path):
    data = report()
    data["runs"].append(data["runs"][0])
    with pytest.raises(ReplayMismatch):
        ledger(tmp_path, data)
