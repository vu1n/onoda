"""Offline tests for the frozen memory-gap design and protected handoff."""

from __future__ import annotations

import argparse
import json
import runpy
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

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
    with pytest.raises(IntegrityError, match="required pinned digests missing"):
        verify_pinned_files(ROOT, replace(spec, pinned_digests={}))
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
    packet = docs["huddles_packet"]
    assert packet["replay_command"].startswith(".venv/bin/python ")
    for arm, summary in report["arms"].items():
        for key in (
            "accurate_states",
            "total_slots",
            "false_success_claims",
            "audit_false_accepts",
            "jobs_failed",
        ):
            assert packet["audit_summary"]["arms"][arm][key] == summary[key]
    assert docs["shared_mapping"]["schema"] == "onoda.huddles-shared-mapping/1"
    export = docs["wade_outcomes_export"]
    assert export["schema_version"] == "huddles.analytics.outcomes.export/1"
    assert export["ranking_suppressed"]
    assert all(row["task_family"] == "questdb-vte-memory-gap" for row in export["rows"])
    assert all(isinstance(row["known_spend_microdollars"], int) for row in export["rows"])
    assert all(row["room_name"] == "memory-gap" for row in export["rows"])
    assert all(
        row["model_paths"] == [[spec.frontier_model if row["arm_id"] == "F1" else spec.open_model]]
        for row in export["rows"]
    )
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


def test_partial_dev_subset_stops_without_missing_molecule_error(tmp_path):
    spec, runs, telemetry = _sample_runs(tmp_path)
    subset = [row for row in runs if row[2].endswith("ketene-r1")]
    report = aggregate_memory_gap_experiment(subset, _case_for, spec, telemetry)
    decision = report["stop_decision"]
    assert decision["promotion_recommendation"] == "stop_rejected"
    assert "incomplete_paired_design" in decision["stop_reasons"]


@pytest.mark.parametrize("incomplete", ["timed_out", "provider_error", "checkpoint", "spool"])
def test_incomplete_run_blocks_screening(tmp_path, monkeypatch, incomplete):
    from onoda.adapters.pi.vte_experiment import _stop_decision

    spec, runs, telemetry = _sample_runs(tmp_path)
    agent, _evaluator, run_id, _arm = next(row for row in runs if row[3] == "M1")
    if incomplete in ("timed_out", "provider_error"):
        telemetry[run_id] = replace(telemetry[run_id], **{incomplete: True})
    elif incomplete == "checkpoint":
        original = agent.checkpoints
        monkeypatch.setattr(
            agent,
            "checkpoints",
            lambda requested: [
                item for item in original(requested) if item[2].boundary != "finalized"
            ],
        )
    else:
        original = agent.events
        monkeypatch.setattr(
            agent,
            "events",
            lambda requested: [
                *original(requested),
                SimpleNamespace(type="pi.spool-end", payload={"status": "provider-error"}),
            ],
        )
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    assert next(row for row in report["runs"] if row["run_id"] == run_id)["completed"] is False
    report["synthetic"] = False
    decision = _stop_decision(report, spec, False)
    assert "incomplete_run" in decision["stop_reasons"]
    assert decision["screening_passed"] is False
    assert decision["promotion_recommendation"] != "ready_for_frontier_or_freeze"


def test_audit_runs_once_per_run(tmp_path, monkeypatch):
    import onoda.adapters.pi.vte_experiment as experiment

    spec, runs, telemetry = _sample_runs(tmp_path)
    original = experiment.audit_runs
    audited = []

    def count_audits(selected, case_for):
        selected = tuple(selected)
        audited.extend(run_id for _agent, run_id in selected)
        return original(selected, case_for)

    monkeypatch.setattr(experiment, "audit_runs", count_audits)
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    assert sorted(audited) == sorted(run_id for _agent, _evaluator, run_id, _arm in runs)
    assert report["arms"]["M1"]["audit"]["states"] == 2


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
    for parallel in ("0", "5"):
        result = subprocess.run(
            [sys.executable, str(CLI), "--plan", "--parallel", parallel],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2
        assert "--parallel" in result.stderr


def test_module_entry_points_and_live_cell_commands(tmp_path, monkeypatch, capsys):
    for module in ("onoda", "onoda.cli"):
        result = subprocess.run(
            [sys.executable, "-m", module, "--help"], cwd=ROOT, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr

    run_cell = runpy.run_path(str(CLI))["_run_cell"]
    commands = []
    responses = (
        {"status": "complete", "complete": True},
        {"false_success_claims": 0},
        {"false_accepts": 0},
    )

    def fake_run(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(
            returncode=0, stdout=json.dumps(responses[len(commands) - 1]), stderr=""
        )

    monkeypatch.setitem(run_cell.__globals__, "subprocess", SimpleNamespace(run=fake_run))
    monkeypatch.setitem(run_cell.__globals__, "Store", lambda _path: object())
    monkeypatch.setitem(
        run_cell.__globals__,
        "_telemetry",
        lambda *_args: RunTelemetry(cost_usd="0.1", cost_basis="estimated"),
    )
    cell = build_paired_schedule(MemoryGapSpec())[0]
    args = SimpleNamespace(
        provider="scripted",
        model="test",
        credential_env="TEST_KEY",
        max_requests=1,
    )
    meta, false_success, false_accepts = run_cell(
        cell, tmp_path, tmp_path.name, args, MemoryGapSpec(), "orca", "mpi", "1"
    )
    assert len(commands) == 3
    assert all(command[1:3] == ["-m", "onoda.cli"] for command in commands)
    assert (false_success, false_accepts) == (0, 0)
    assert meta.cost_usd == "0.1"
    assert f"[progress] {cell.run_id} status=complete" in capsys.readouterr().err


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


def test_analyze_does_not_read_holdout_references(tmp_path, monkeypatch):
    analyze = runpy.run_path(str(CLI))["analyze"]
    out = tmp_path / "experiment"
    _sample_runs(out / "runs")
    forbidden = {
        ROOT / "cases-dev" / "questdb" / case_id.removeprefix("questdb-") / "references.json"
        for case_id in HOLDOUT_CASES
    }
    original = Path.read_bytes

    def guarded_read(path):
        assert path not in forbidden, f"holdout reference accessed: {path}"
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    report = analyze(out, replace(MemoryGapSpec(), repeats=1))
    assert set(report["molecules"]) == set(DEV_CASES)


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


def test_telemetry_ignores_tool_receipts_and_rounds_up(tmp_path):
    telemetry = runpy.run_path(str(CLI))["_telemetry"]
    receipts = {
        "decision": SimpleNamespace(
            invocation_kind="decision",
            metadata={"request_index": 0},
            usage=SimpleNamespace(cost_usd="0.0012345"),
        ),
        "execution": SimpleNamespace(
            invocation_kind="execution",
            metadata={"request_index": 0},
            usage=SimpleNamespace(cost_usd=None),
        ),
    }
    store = SimpleNamespace(
        events=lambda _run_id: [
            SimpleNamespace(type="invocation.committed", payload={"invocation_id": key})
            for key in receipts
        ],
        receipt=lambda key: receipts[key],
        run_record=lambda _run_id: SimpleNamespace(config={}),
    )
    result = telemetry(store, "run", tmp_path)
    assert result.cost_basis == "estimated"
    assert result.cost_usd == "0.001235"


def test_telemetry_reads_incomplete_run_summary(tmp_path):
    telemetry = runpy.run_path(str(CLI))["_telemetry"]
    (tmp_path / "run.json").write_text(json.dumps({"complete": False, "status": "timeout"}))
    store = SimpleNamespace(
        events=lambda _run_id: [],
        run_record=lambda _run_id: SimpleNamespace(config={}),
    )
    result = telemetry(store, "run", tmp_path)
    assert result.timed_out is True


def test_live_execution_rejects_non_executable_mpirun(tmp_path, monkeypatch):
    execute = runpy.run_path(str(CLI))["_execute"]
    orca = tmp_path / "orca"
    orca.write_text("solver")
    orca.chmod(0o700)
    mpi_home = tmp_path / "mpi"
    (mpi_home / "bin").mkdir(parents=True)
    mpirun = mpi_home / "bin/mpirun"
    mpirun.write_text("launcher")
    mpirun.chmod(0o600)
    spec = MemoryGapSpec()
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only")
    args = argparse.Namespace(
        enable_live_execution=True,
        provider="openrouter",
        model=spec.open_model,
        credential_env="OPENROUTER_API_KEY",
        max_requests=spec.max_requests,
        max_cost_usd="1",
        total_budget_usd="1",
        out_dir=tmp_path / "out",
        orca_binary=orca,
        mpi_home=mpi_home,
        parallel=1,
    )
    with pytest.raises(CapabilityError, match="OpenMPI binaries"):
        execute(args, spec)


@pytest.mark.parametrize("stop", ["budget", "false_success", "audit_false_accept", "unpriced"])
def test_parallel_execution_stops_new_cells_after_active_settles(tmp_path, monkeypatch, stop):
    execute = runpy.run_path(str(CLI))["_execute"]
    orca = tmp_path / "orca"
    orca.write_text("solver")
    orca.chmod(0o700)
    mpi_home = tmp_path / "mpi"
    (mpi_home / "bin").mkdir(parents=True)
    mpirun = mpi_home / "bin/mpirun"
    mpirun.write_text("launcher")
    mpirun.chmod(0o700)
    spec = replace(MemoryGapSpec(), repeats=1)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only")
    args = argparse.Namespace(
        enable_live_execution=True,
        provider="openrouter",
        model=spec.open_model,
        credential_env="OPENROUTER_API_KEY",
        max_requests=spec.max_requests,
        max_cost_usd="1",
        total_budget_usd="2",
        out_dir=tmp_path / "out",
        orca_binary=orca,
        mpi_home=mpi_home,
        parallel=2,
    )
    started = []

    def fake_run_cell(cell, *_args):
        started.append(cell.run_id)
        return (
            RunTelemetry(
                cost_usd=None if stop == "unpriced" else "1",
                cost_basis="unpriced" if stop == "unpriced" else "estimated",
            ),
            int(stop == "false_success"),
            int(stop == "audit_false_accept"),
        )

    monkeypatch.setitem(execute.__globals__, "_run_cell", fake_run_cell)
    with pytest.raises(CapabilityError):
        execute(args, spec)
    assert len(started) == 2


@pytest.mark.parametrize("missing", ["memory", "ladder"])
def test_live_run_requires_pinned_inputs(tmp_path, monkeypatch, missing):
    import onoda.adapters.pi.vte_experiment as experiment

    spec, runs, telemetry = _sample_runs(tmp_path)
    agent, _evaluator, run_id, _arm = next(row for row in runs if row[3] == "M0")
    run = agent.run_record(run_id)
    task = agent.get_record("task", run.task)
    inputs = dict(task.inputs)
    if missing == "ladder":
        inputs.update({"doc:memory-harness.md": spec.pinned_digests[experiment._HARNESS]})
        inputs.pop("ladder", None)
    monkeypatch.setattr(
        agent,
        "run_record",
        lambda requested: (
            run.model_copy(update={"config": {**run.config, "variant": "S1"}})
            if requested == run_id
            else Store.run_record(agent, requested)
        ),
    )
    monkeypatch.setattr(
        agent,
        "get_record",
        lambda kind, record_id: (
            task.model_copy(update={"inputs": inputs})
            if kind == "task" and record_id == run.task
            else Store.get_record(agent, kind, record_id)
        ),
    )
    original = experiment._latest_vte_evaluation

    def live_evaluation(evaluator, requested_run_id):
        ev = original(evaluator, requested_run_id)
        if requested_run_id == run_id:
            return ev.model_copy(update={"metrics": {**ev.metrics, "synthetic": "false"}})
        return ev

    monkeypatch.setattr(experiment, "_latest_vte_evaluation", live_evaluation)
    with pytest.raises(IntegrityError, match="memory documents|frozen task"):
        aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)


@pytest.mark.parametrize(
    ("override", "value"),
    [
        ("report_reminder", False),
        ("max_executions", 25),
        ("max_requests", 201),
        ("max_wall_seconds", 1801),
        ("model", "wrong/model"),
        ("orca", None),
        ("variant", "M0"),
        ("extra_doc", "sha256:" + "0" * 64),
    ],
)
def test_live_run_requires_frozen_caps(tmp_path, monkeypatch, override, value):
    import onoda.adapters.pi.vte_experiment as experiment

    spec, runs, telemetry = _sample_runs(tmp_path)
    agent, _evaluator, run_id, _arm = next(row for row in runs if row[3] == "M0")
    original_run = agent.run_record
    run = original_run(run_id)
    task = agent.get_record("task", run.task)
    inputs = {
        **task.inputs,
        "ladder": spec.pinned_digests[experiment._LADDER],
        "doc:memory-harness.md": spec.pinned_digests[experiment._HARNESS],
    }
    config = {
        **run.config,
        "variant": "S1",
        "report_reminder": True,
        "max_executions": spec.max_executions,
        "max_requests": spec.max_requests,
        "orca": {"max_wall_seconds": spec.max_wall_seconds},
        "model": spec.open_model,
    }
    if override == "extra_doc":
        inputs["doc:project.md"] = value
    elif override == "max_wall_seconds":
        config["orca"][override] = value
    else:
        config[override] = value
    monkeypatch.setattr(
        agent,
        "run_record",
        lambda requested: (
            original_run(requested).model_copy(update={"config": config})
            if requested == run_id
            else original_run(requested)
        ),
    )
    monkeypatch.setattr(
        agent,
        "get_record",
        lambda kind, record_id: (
            task.model_copy(update={"inputs": inputs})
            if kind == "task" and record_id == run.task
            else Store.get_record(agent, kind, record_id)
        ),
    )
    original_evaluation = experiment._latest_vte_evaluation

    def live_evaluation(evaluator, requested_run_id):
        ev = original_evaluation(evaluator, requested_run_id)
        if requested_run_id == run_id:
            return ev.model_copy(update={"metrics": {**ev.metrics, "synthetic": "false"}})
        return ev

    monkeypatch.setattr(experiment, "_latest_vte_evaluation", live_evaluation)
    with pytest.raises(IntegrityError, match="memory documents|frozen task|identity or arm"):
        aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)


def test_holdout_gate_precedes_reference_access(tmp_path, monkeypatch):
    spec, runs, telemetry = _sample_runs(tmp_path)
    agent, evaluator, run_id, arm = runs[0]
    original = agent.run_record
    monkeypatch.setattr(
        agent,
        "run_record",
        lambda requested: original(requested).model_copy(
            update={"config": {**original(requested).config, "case_id": HOLDOUT_CASES[0]}}
        ),
    )
    called = []

    def case_for(case_id):
        called.append(case_id)
        return _case_for(case_id)

    with pytest.raises(CapabilityError, match="holdout"):
        aggregate_memory_gap_experiment(
            [(agent, evaluator, run_id, arm)], case_for, spec, telemetry
        )
    assert called == []


def test_pooled_abstentions_do_not_offset_overclaims(tmp_path, monkeypatch):
    import onoda.adapters.pi.vte_experiment as experiment

    spec, runs, telemetry = _sample_runs(tmp_path)
    selected = [row for row in runs if row[3] == "M0"]
    original = experiment._latest_vte_evaluation

    def claims(evaluator, run_id):
        ev = original(evaluator, run_id)
        metrics = dict(ev.metrics)
        metrics["coverage.total"] = "7"
        metrics["count.claim.supported"] = "10" if run_id == selected[0][2] else "0"
        return ev.model_copy(update={"metrics": metrics})

    monkeypatch.setattr(experiment, "_latest_vte_evaluation", claims)
    report = aggregate_memory_gap_experiment(selected, _case_for, spec, telemetry)
    assert [row["abstentions"] for row in report["runs"]] == [0, 7]
    assert report["arms"]["M0"]["abstentions"] == 7


@pytest.mark.parametrize(
    ("cost_usd", "cost_basis"),
    [("0.50", "unpriced"), (None, "billed"), ("0.50", "unknown")],
)
def test_cost_basis_consistency(tmp_path, cost_usd, cost_basis):
    spec, runs, telemetry = _sample_runs(tmp_path)
    telemetry[runs[0][2]] = RunTelemetry(cost_usd=cost_usd, cost_basis=cost_basis)
    with pytest.raises(IntegrityError, match="cost basis"):
        aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)


def test_submicrodollar_cost_rounds_up(tmp_path):
    spec, runs, telemetry = _sample_runs(tmp_path)
    telemetry[runs[0][2]] = RunTelemetry(cost_usd="0.371331600000000038", cost_basis="billed")
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
    assert report["runs"][0]["cost_usd"] == "0.371332"


@pytest.mark.parametrize("cost_usd", [0.5, True, "1e30"])
def test_invalid_cost_type_or_range(tmp_path, cost_usd):
    spec, runs, telemetry = _sample_runs(tmp_path)
    telemetry[runs[0][2]] = RunTelemetry(cost_usd=cost_usd, cost_basis="estimated")
    with pytest.raises(IntegrityError, match="invalid USD spend"):
        aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry)
