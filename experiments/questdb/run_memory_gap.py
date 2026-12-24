#!/usr/bin/env python3
"""Offline-first QUESTDB memory-gap planner, analyzer and explicitly gated live runner."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from onoda.adapters.pi.vte_diagnostics import reconcile_jobs  # noqa: E402
from onoda.adapters.pi.vte_experiment import (  # noqa: E402
    MemoryGapSpec,
    RunTelemetry,
    aggregate_memory_gap_experiment,
    build_paired_schedule,
    export_experiment_handoff,
    verify_pinned_files,
)
from onoda.canonical import sha256_digest  # noqa: E402
from onoda.errors import CapabilityError, IntegrityError  # noqa: E402
from onoda.science.orca_broker import parse_journal  # noqa: E402
from onoda.science.vte import load_vte_case, load_vte_references, vte_case_manifests  # noqa: E402
from onoda.store import Store  # noqa: E402


def _json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _case_for(case_id: str):
    manifests = vte_case_manifests(ROOT / "cases-dev" / "questdb")
    case = load_vte_case(manifests[case_id])
    return case, load_vte_references(case)


def _telemetry(store: Store, run_id: str, directory: Path) -> RunTelemetry:
    summary_file = directory / "run.json"
    summary = json.loads(summary_file.read_text()) if summary_file.exists() else {}
    provider_error = summary.get("status") == "provider-error"
    timed_out = summary.get("status") == "timeout" or summary.get("complete") is False
    meta_file = directory / "telemetry.json"
    if meta_file.exists():
        saved = json.loads(meta_file.read_text())
        if summary_file.exists():
            saved.update(provider_error=provider_error, timed_out=timed_out)
        return RunTelemetry(**saved)
    costs = []
    unknown = False
    for event in store.events(run_id):
        if event.type != "invocation.committed":
            continue
        receipt = store.receipt(event.payload["invocation_id"])
        if receipt.invocation_kind != "decision":
            continue
        if receipt.usage.cost_usd is None:
            unknown = True
        else:
            costs.append(Decimal(receipt.usage.cost_usd))
    journal_digest = store.run_record(run_id).config.get("broker_journal")
    solver_seconds = None
    if isinstance(journal_digest, str):
        entries = parse_journal(store.get_bytes(journal_digest), f"broker journal {run_id}")
        executed = [e for e in entries if e.event == "reply" and e.executed_here]
        if all(e.duration_ms is not None for e in executed):
            # Count every host execution, including a failed or unspooled job.
            solver_seconds = (
                sum(e.duration_ms for e in executed if e.duration_ms is not None) + 999
            ) // 1000
    return RunTelemetry(
        cost_usd=(
            format(
                sum(costs, Decimal(0)).quantize(Decimal("0.000001"), rounding=ROUND_CEILING), "f"
            )
            if costs and not unknown
            else None
        ),
        cost_basis="estimated" if costs and not unknown else "unpriced",
        solver_wall_seconds=solver_seconds,
        provider_error=provider_error,
        timed_out=timed_out,
    )


def analyze(out_dir: Path, spec: MemoryGapSpec) -> dict:
    if out_dir.resolve().is_relative_to(ROOT / "experiments/questdb/runs"):
        raise CapabilityError("write analysis outside experiments/questdb/runs")
    runs = []
    telemetry = {}
    for directory in sorted((out_dir / "runs").glob("*")):
        if not (directory / "store").is_dir() or not (directory / "evaluator").is_dir():
            continue
        agent = Store(directory / "store")
        evaluator = Store(directory / "evaluator", allowed_visibility=("evaluator",))
        run_id = directory.name
        arm = run_id.split("-", 1)[0]
        telemetry[run_id] = _telemetry(agent, run_id, directory)
        runs.append((agent, evaluator, run_id, arm))
    if not runs:
        raise IntegrityError(f"no completed run stores under {out_dir / 'runs'}")
    report = aggregate_memory_gap_experiment(runs, _case_for, spec, telemetry=telemetry)
    event_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    needles = []
    for case_id in sorted(report["molecules"]):
        path = ROOT / "cases-dev" / "questdb" / case_id.removeprefix("questdb-") / "references.json"
        data = path.read_bytes()
        needles.extend((data, sha256_digest(data)))
    handoff = export_experiment_handoff(
        report,
        room="local-mock://questdb-memory-gap",
        room_id="questdb-memory-gap",
        event_time=event_time,
        protected_needles=needles,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    for filename, document in (
        ("memory-gap-report.json", report),
        ("huddles-packet.json", handoff["huddles_packet"]),
        ("shared-outcome-mapping.json", handoff["shared_mapping"]),
        ("wade-outcomes-export.json", handoff["wade_outcomes_export"]),
    ):
        (out_dir / filename).write_text(_json(document))
    return report


def _positive_usd(value: str | None, flag: str) -> Decimal:
    try:
        amount = Decimal(value) if value is not None else Decimal("NaN")
    except InvalidOperation as exc:
        raise CapabilityError(f"{flag} must be a positive decimal amount") from exc
    if not amount.is_finite() or amount <= 0:
        raise CapabilityError(f"{flag} must be a positive decimal amount")
    return amount


def _run_cell(cell, out, work_prefix, args, spec, orca, mpi, per_run_cap):
    directory = out / "runs" / cell.run_id
    directory.mkdir(parents=True)
    work = Path("/tmp") / f"qmg-{work_prefix}-{cell.order_index}"
    if work.exists():
        raise CapabilityError(f"work directory already exists: {work}")
    cmd = [
        sys.executable,
        "-m",
        "onoda.cli",
        "pi",
        "run-vte",
        cell.case_id,
        "--variant",
        "S1",
        "--run-id",
        cell.run_id,
        "--store",
        str(directory / "store"),
        "--work-dir",
        str(work),
        "--live",
        "--provider",
        args.provider,
        "--model",
        args.model,
        "--credential-env",
        args.credential_env,
        "--max-requests",
        str(args.max_requests),
        "--max-cost-usd",
        str(per_run_cap),
        "--enable-live-execution",
        "--orca-binary",
        str(orca),
        "--orca-work-root",
        str(directory / "jobs"),
        "--orca-cache",
        str(directory / "orca-cache"),
        "--orca-mpi-home",
        str(mpi),
        "--max-wall-seconds",
        str(spec.max_wall_seconds),
        "--max-executions",
        str(spec.max_executions),
        "--timeout",
        str(spec.timeout_seconds),
        "--ladder",
        str(ROOT / cell.ladder_file),
        "--report-reminder",
    ]
    for doc in cell.memory_files:
        cmd.extend(("--doc", str(ROOT / doc)))
    started = time.monotonic_ns()
    run = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    ran = time.monotonic_ns()
    (directory / "run.json").write_text(run.stdout)
    (directory / "run.err").write_text(run.stderr)
    if run.returncode:
        raise RuntimeError(f"{cell.run_id} run-vte failed ({run.returncode}): {run.stderr[-1000:]}")
    run_summary = json.loads((directory / "run.json").read_text())
    evaluate = subprocess.run(
        [
            sys.executable,
            "-m",
            "onoda.cli",
            "pi",
            "evaluate-vte",
            cell.run_id,
            "--store",
            str(directory / "store"),
            "--evaluator-store",
            str(directory / "evaluator"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    evaluated = time.monotonic_ns()
    if evaluate.returncode:
        raise RuntimeError(f"{cell.run_id} evaluate-vte failed: {evaluate.stderr[-1000:]}")
    (directory / "evaluate.json").write_text(evaluate.stdout)
    audit = subprocess.run(
        [
            sys.executable,
            "-m",
            "onoda.cli",
            "vte",
            "audit",
            cell.run_id,
            "--store",
            str(directory / "store"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    audited = time.monotonic_ns()
    if audit.returncode:
        raise RuntimeError(f"{cell.run_id} audit failed: {audit.stderr[-1000:]}")
    (directory / "audit.json").write_text(audit.stdout)
    store = Store(directory / "store")
    meta = _telemetry(store, cell.run_id, directory)
    finished = time.monotonic_ns()
    meta = RunTelemetry(
        cost_usd=meta.cost_usd,
        cost_basis=meta.cost_basis,
        run_wall_seconds=(finished - started) // 1_000_000_000,
        solver_wall_seconds=meta.solver_wall_seconds,
        provider_error=run_summary.get("status") == "provider-error",
        timed_out=run_summary.get("status") == "timeout" or run_summary.get("complete") is False,
    )
    (directory / "telemetry.json").write_text(_json(meta.__dict__))
    if "launch" in run_summary:
        digest = store.run_record(cell.run_id).config["broker_journal"]
        entries = parse_journal(store.get_bytes(digest), f"broker journal {cell.run_id}")
        diagnostics = {
            "schema": "onoda.memory-gap-diagnostics/1",
            "run_id": cell.run_id,
            "launch": run_summary["launch"],
            "phase_ns": {
                "run_vte": ran - started,
                "evaluate": evaluated - ran,
                "audit": audited - evaluated,
                "telemetry": finished - audited,
            },
            "jobs": asdict(reconcile_jobs(store, cell.run_id, entries, directory / "jobs")),
        }
        (directory / "diagnostics.json").write_text(_json(diagnostics))
    false_success_claims = int(json.loads(evaluate.stdout)["false_success_claims"])
    false_accepts = int(json.loads(audit.stdout)["false_accepts"])
    print(
        f"[progress] {cell.run_id} status={run_summary.get('status')} "
        f"wall={meta.run_wall_seconds}s cost=${meta.cost_usd} "
        f"false_success={false_success_claims} false_accepts={false_accepts}",
        file=sys.stderr,
        flush=True,
    )
    return meta, false_success_claims, false_accepts


def _execute(args: argparse.Namespace, spec: MemoryGapSpec) -> None:
    if not 1 <= args.parallel <= 4:
        raise CapabilityError("--parallel must be between 1 and 4")
    required = (
        "provider",
        "model",
        "credential_env",
        "max_requests",
        "max_cost_usd",
        "total_budget_usd",
        "out_dir",
    )
    missing = [name for name in required if getattr(args, name) is None]
    if not args.enable_live_execution or missing:
        raise CapabilityError(
            f"live execution disabled or required flags missing: {', '.join(missing)}"
        )
    if (
        args.provider != "openrouter"
        or args.model != spec.open_model
        or args.credential_env != "OPENROUTER_API_KEY"
    ):
        raise CapabilityError(
            "provider, model, and credential must match the frozen open-model arm"
        )
    if not os.environ.get(args.credential_env):
        raise CapabilityError(f"{args.credential_env} is empty")
    if args.max_requests != spec.max_requests:
        raise CapabilityError("--max-requests must match the frozen cap of 200")
    per_run_cap = _positive_usd(args.max_cost_usd, "--max-cost-usd")
    total_cap = _positive_usd(args.total_budget_usd, "--total-budget-usd")
    orca = Path(args.orca_binary or Path.home() / "code/onoda/orca-6.1.1/orca")
    mpi = Path(args.mpi_home or Path.home() / "code/onoda/orca-openmpi")
    if (
        not orca.is_file()
        or not os.access(orca, os.X_OK)
        or not (mpi / "bin/mpirun").is_file()
        or not os.access(mpi / "bin/mpirun", os.X_OK)
    ):
        raise CapabilityError("ORCA and OpenMPI binaries must exist before live execution")
    verify_pinned_files(ROOT, spec)
    out = args.out_dir.resolve()
    if out.is_relative_to(ROOT / "experiments/questdb/runs"):
        raise CapabilityError("write live runs outside experiments/questdb/runs")
    if out.exists() and any(out.iterdir()):
        raise CapabilityError(
            "live out-dir must be empty; resumptions need a separate reviewed plan"
        )
    # The main thread owns reservations and spend; workers only run isolated cells.
    spent = Decimal(0)
    schedule = build_paired_schedule(spec)
    work_prefix = hashlib.sha256(str(out).encode()).hexdigest()[:8]

    def check_result(cell, result):
        nonlocal spent
        meta, false_success_claims, false_accepts = result
        if meta.cost_usd is None:
            raise CapabilityError(f"{cell.run_id}: unpriced run; cannot enforce total budget")
        spent += Decimal(meta.cost_usd)
        if spent > total_cap:
            raise CapabilityError("total spend exceeded --total-budget-usd")
        if false_success_claims > 0 or false_accepts > 0:
            raise CapabilityError(f"{cell.run_id}: false success or audit false accept; stopped")

    if args.parallel == 1:
        for cell in schedule:
            if spent + per_run_cap > total_cap:
                raise CapabilityError("total budget cannot reserve the next run")
            check_result(
                cell, _run_cell(cell, out, work_prefix, args, spec, orca, mpi, per_run_cap)
            )
    else:
        with ThreadPoolExecutor(max_workers=args.parallel) as executor:
            pending = {}
            in_flight_reserved = Decimal(0)
            next_index = 0
            error = None
            while pending or (next_index < len(schedule) and error is None):
                while error is None and next_index < len(schedule) and len(pending) < args.parallel:
                    if spent + in_flight_reserved + per_run_cap > total_cap:
                        if not pending:
                            error = CapabilityError("total budget cannot reserve the next run")
                        break
                    cell = schedule[next_index]
                    in_flight_reserved += per_run_cap
                    pending[
                        executor.submit(
                            _run_cell, cell, out, work_prefix, args, spec, orca, mpi, per_run_cap
                        )
                    ] = cell
                    next_index += 1
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    cell = pending.pop(future)
                    in_flight_reserved -= per_run_cap
                    try:
                        check_result(cell, future.result())
                    except Exception as exc:
                        if error is None:
                            error = exc
            if error is not None:
                raise error
    analyze(out, spec)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--analyze", type=Path, metavar="OUT_DIR")
    mode.add_argument("--execute", action="store_true")
    parser.add_argument("--enable-live-execution", action="store_true")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--credential-env")
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--max-cost-usd")
    parser.add_argument("--total-budget-usd")
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--orca-binary")
    parser.add_argument("--mpi-home")
    parser.add_argument("--parallel", type=int, default=1)
    args = parser.parse_args(argv)
    spec = MemoryGapSpec()
    try:
        verify_pinned_files(ROOT, spec)
        if not 1 <= args.parallel <= 4:
            raise CapabilityError("--parallel must be between 1 and 4")
        if args.plan:
            print(
                _json(
                    {
                        "spec": spec.to_dict(),
                        "schedule": [cell.__dict__ for cell in build_paired_schedule(spec)],
                    }
                ),
                end="",
            )
        elif args.analyze:
            print(_json(analyze(args.analyze, spec)["stop_decision"]), end="")
        else:
            _execute(args, spec)
    except (CapabilityError, IntegrityError) as exc:
        print(f"run_memory_gap.py: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
