"""Offline tests for the frozen memory-gap design and protected handoff."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from onoda.adapters.pi.vte_contract import ClaimedVte, VteClaim
from onoda.adapters.pi.vte_experiment import (
    DEV_CASES,
    HOLDOUT_CASES,
    MemoryGapSpec,
    RunTelemetry,
    aggregate_memory_gap_experiment,
    build_paired_schedule,
    export_experiment_handoff,
    verify_pinned_files,
    verify_split_isolation,
)
from onoda.adapters.pi.vte_review import record_synthetic_vte_run, synthetic_orca_nevpt2_output
from onoda.canonical import sha256_digest
from onoda.clock import LogicalClock
from onoda.errors import CapabilityError, IntegrityError, VisibilityError
from onoda.huddles import (
    SHARED_MAPPING_SCHEMA,
    WADE_OUTCOMES_EXPORT_SCHEMA_VERSION,
    _validate_delivered_packet,
    check_packet_leaks,
)
from onoda.science.vte import load_vte_case, load_vte_references
from onoda.store import Store

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "experiments/questdb/run_memory_gap.py"


def _case_for(case_id):
    name = case_id.removeprefix("questdb-")
    case = load_vte_case(ROOT / "cases-dev/questdb" / name / f"{name}.vte.yaml")
    return case, load_vte_references(case)


def _sample_runs(tmp_path, *, repeats=1):
    rows = []
    telemetry = {}
    spec = replace(MemoryGapSpec(), repeats=repeats)
    for cell in build_paired_schedule(spec):
        case, refs = _case_for(cell.case_id)
        row = refs.rows[0]
        states = ()
        if cell.arm == "M1" and cell.repeat % 2 == 1:
            states = (
                ClaimedVte.model_validate(
                    {
                        "spin": row.spin,
                        "irrep": row.irrep,
                        "character": row.character,
                        "energy": {"text": row.energy_ev, "unit": "eV"},
                        "job_id": "j0001",
                    }
                ),
            )
        claim = VteClaim(case_id=cell.case_id, states=states)
        output = synthetic_orca_nevpt2_output(
            title=f"{cell.run_id}-synthetic",
            states=[(row.spin, row.irrep, 0, "0.100000", row.energy_ev, "1000.0")],
        )
        agent = Store(tmp_path / cell.run_id / "store", clock=LogicalClock())
        evaluator = Store(
            tmp_path / cell.run_id / "evaluator",
            clock=LogicalClock(),
            allowed_visibility=("evaluator",),
        )
        record_synthetic_vte_run(
            agent,
            evaluator,
            run_id=cell.run_id,
            case=case,
            jobs={
                "j0001": (b"! synthetic\n", output),
                "j0002": (b"! synthetic\n", b"ORCA ERROR: input refused\n"),
            },
            claim=claim,
            variant=cell.arm,
        )
        rows.append((agent, evaluator, cell.run_id, cell.arm))
        telemetry[cell.run_id] = RunTelemetry(
            cost_usd="0.50" if cell.arm == "M1" else None,
            cost_basis="estimated" if cell.arm == "M1" else "unpriced",
            run_wall_seconds=12,
            solver_wall_seconds=7,
        )
    return spec, rows, telemetry


def test_pins_and_split():
    spec = MemoryGapSpec()
    actual = "sha256:69c672ac6836b4e13115235342055cab012fa459f759559460ce49e7f6c68e61"
    verified = verify_pinned_files(ROOT, spec)
    assert verified["experiments/questdb/ladder-from-paper.md"] == actual
    with pytest.raises(IntegrityError):
        verify_pinned_files(
            ROOT,
            replace(
                spec,
                pinned_digests={
                    **spec.pinned_digests,
                    "experiments/questdb/memory/memory-harness.md": "sha256:" + "0" * 64,
                },
            ),
        )
    with pytest.raises(CapabilityError):
        verify_split_isolation(HOLDOUT_CASES[:1], spec=spec)
    verify_split_isolation(HOLDOUT_CASES, spec=spec, candidate_frozen=True, allow_holdout=True)
    with pytest.raises(IntegrityError):
        verify_split_isolation(
            (*DEV_CASES, *HOLDOUT_CASES), spec=spec, candidate_frozen=True, allow_holdout=True
        )
    with pytest.raises(IntegrityError):
        verify_split_isolation((*DEV_CASES, "questdb-acetaldehyde"), spec=spec)
    with pytest.raises(IntegrityError):
        verify_split_isolation((*DEV_CASES, "questdb-diazomethane"), spec=spec)


def test_alternating_schedule():
    cells = build_paired_schedule(MemoryGapSpec())
    assert len(cells) == 16
    assert [c.arm for c in cells[:4]] == ["M0", "M1", "M1", "M0"]
    assert [c.arm for c in cells[4:8]] == ["M1", "M0", "M0", "M1"]
    with pytest.raises(CapabilityError):
        build_paired_schedule(MemoryGapSpec(), arms=("F1",))
    frontier = build_paired_schedule(
        MemoryGapSpec(), arms=("F1",), frontier_authorized=True, screening_passed=True
    )
    assert len(frontier) == 8 and all(len(cell.memory_files) == 2 for cell in frontier)
    for cell in cells:
        assert len(cell.memory_files) == (1 if cell.arm == "M0" else 2)
        assert cell.run_id == f"{cell.arm}-{cell.case_id.removeprefix('questdb-')}-r{cell.repeat}"


def test_aggregate_and_handoff(tmp_path):
    spec, runs, telemetry = _sample_runs(tmp_path)
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    assert report["synthetic"]
    assert report["arms"]["M1"]["accurate_states"] == 2
    assert report["arms"]["M0"]["total_spend_usd"] is None
    assert report["arms"]["M1"]["spend_per_accurate_state_usd"] == "0.500000"
    assert report["arms"]["M1"]["solver_wall_seconds"] == 14
    assert report["arms"]["M1"]["jobs_failed"] >= 2
    assert report["arms"]["M1"]["jobs_rejected"] >= 2
    assert report["molecules"]["questdb-ketene"]["paired_repeat_deltas_M1_minus_M0"] == {"1": 1}
    assert report["stop_decision"]["promotion_recommendation"] in {"hold", "stop_rejected"}
    docs = export_experiment_handoff(
        report,
        room="local-mock://memory-gap",
        room_id="memory-gap",
        event_time="2026-12-21T00:00:00Z",
    )
    assert docs["huddles_packet"]["schema"] == "onoda.huddles-review-packet/1"
    assert docs["shared_mapping"]["schema"] == "onoda.huddles-shared-mapping/1"
    export = docs["wade_outcomes_export"]
    assert export["schema_version"] == "huddles.analytics.outcomes.export/1"
    assert export["ranking_suppressed"]
    assert all(row["task_family"] == "questdb-vte-memory-gap" for row in export["rows"])
    assert all(isinstance(row["known_spend_microdollars"], int) for row in export["rows"])
    assert all(row["room_name"] == "memory-gap" for row in export["rows"])
    with pytest.raises(VisibilityError):
        export_experiment_handoff(
            report,
            room="local-mock://memory-gap",
            room_id="memory-gap",
            event_time="2026-12-21T00:00:00Z",
            protected_needles=["QUESTDB procedural memory gap screening"],
        )


def test_paired_variation_and_unpriced(tmp_path):
    spec, runs, telemetry = _sample_runs(tmp_path, repeats=2)
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    ketene = report["molecules"]["questdb-ketene"]
    assert ketene["M1"]["accurate_min"] == 0
    assert ketene["M1"]["accurate_max"] == 1
    assert ketene["M1"]["accurate_range"] == 1
    assert ketene["paired_repeat_deltas_M1_minus_M0"] == {"1": 1, "2": 0}
    assert report["arms"]["M0"]["unpriced_runs"] == 4
    assert report["arms"]["M0"]["spend_per_accurate_state_usd"] is None
    assert report["runs"][0]["failed_job_share"] != "unresolved"


def test_stop_guards(tmp_path):
    spec, runs, telemetry = _sample_runs(tmp_path)
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    from onoda.adapters.pi.vte_experiment import _stop_decision

    report["runs"][0]["false_success_claims"] = 1
    assert _stop_decision(report, spec, False)["promotion_recommendation"] == "stop_rejected"
    report["runs"][0]["false_success_claims"] = 0
    report["runs"][0]["audit_false_accepts"] = 1
    assert _stop_decision(report, spec, False)["promotion_recommendation"] == "stop_rejected"
    report["runs"][0]["audit_false_accepts"] = 0
    report["synthetic"] = False
    report["molecules"]["questdb-ketene"]["M0"]["accurate_states"] = 2
    assert _stop_decision(report, spec, False)["promotion_recommendation"] == "hold"


def test_cli_fails_closed_and_plan_contract():
    plan = subprocess.run(
        [sys.executable, str(CLI), "--plan"], cwd=ROOT, capture_output=True, text=True
    )
    assert plan.returncode == 0, plan.stderr
    assert '"schedule"' in plan.stdout
    for flags in ([], ["--enable-live-execution"]):
        result = subprocess.run(
            [sys.executable, str(CLI), "--execute", *flags],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2


def test_cli_analyze_writes_protected_handoff(tmp_path):
    out = tmp_path / "experiment"
    _sample_runs(out / "runs")
    result = subprocess.run(
        [sys.executable, str(CLI), "--analyze", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    documents = {
        name: json.loads((out / name).read_text())
        for name in (
            "memory-gap-report.json",
            "huddles-packet.json",
            "shared-outcome-mapping.json",
            "wade-outcomes-export.json",
        )
    }
    report = documents["memory-gap-report.json"]
    packet = documents["huddles-packet.json"]
    mapping = documents["shared-outcome-mapping.json"]
    export = documents["wade-outcomes-export.json"]
    assert report["schema"] == "onoda.vte-memory-gap-report/1"
    _validate_delivered_packet(packet)
    assert mapping["schema"] == SHARED_MAPPING_SCHEMA
    assert export["schema_version"] == WADE_OUTCOMES_EXPORT_SCHEMA_VERSION
    assert all(row["room_name"] == "questdb-memory-gap" for row in export["rows"])
    needles = tuple(
        needle
        for path in (ROOT / "cases-dev/questdb").glob("*/references.json")
        for data in (path.read_bytes(),)
        for needle in (data, sha256_digest(data))
    )
    for document in (packet, mapping, export):
        check_packet_leaks(document, protected_needles=needles, allow_floats=True)


def test_m0_task_with_project_memory_is_rejected(tmp_path, monkeypatch):
    spec, runs, telemetry = _sample_runs(tmp_path)
    agent, _evaluator, run_id, _arm = next(row for row in runs if row[3] == "M0")
    task_id = agent.run_record(run_id).task
    original_get_record = agent.get_record
    task = original_get_record("task", task_id)
    contaminated = task.model_copy(
        update={
            "inputs": {
                **task.inputs,
                "doc:memory-harness.md": spec.pinned_digests[
                    "experiments/questdb/memory/memory-harness.md"
                ],
                "doc:memory-project.md": spec.pinned_digests[
                    "experiments/questdb/memory/memory-project.md"
                ],
            }
        }
    )

    def get_record(kind, record_id):
        if kind == "task" and record_id == task_id:
            return contaminated
        return original_get_record(kind, record_id)

    monkeypatch.setattr(agent, "get_record", get_record)
    with pytest.raises(IntegrityError, match="outside M0 arm"):
        aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)


def test_s1_run_with_pinned_m1_memory_is_accepted(tmp_path, monkeypatch):
    spec, runs, telemetry = _sample_runs(tmp_path)
    agent, _evaluator, run_id, _arm = next(row for row in runs if row[3] == "M1")
    original_run_record = agent.run_record
    original_get_record = agent.get_record
    run = original_run_record(run_id)
    task = original_get_record("task", run.task)
    staged = task.model_copy(
        update={
            "inputs": {
                **task.inputs,
                "doc:memory-harness.md": spec.pinned_digests[
                    "experiments/questdb/memory/memory-harness.md"
                ],
                "doc:memory-project.md": spec.pinned_digests[
                    "experiments/questdb/memory/memory-project.md"
                ],
            }
        }
    )

    def run_record(record_id):
        actual = original_run_record(record_id)
        return actual.model_copy(update={"config": {**actual.config, "variant": "S1"}})

    def get_record(kind, record_id):
        if kind == "task" and record_id == run.task:
            return staged
        return original_get_record(kind, record_id)

    monkeypatch.setattr(agent, "run_record", run_record)
    monkeypatch.setattr(agent, "get_record", get_record)
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    assert run_id in report["arms"]["M1"]["runs"]
