"""Frozen, offline QUESTDB memory-gap schedule and evaluator-side aggregation."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from onoda.adapters.pi.vte import (
    _latest_vte_evaluation,
    ratio_text,
    vte_job_counts,
)
from onoda.adapters.pi.vte_audit import audit_runs
from onoda.errors import CapabilityError, IntegrityError
from onoda.huddles import (
    _MAX_USD,
    WadeOutcomeInput,
    build_review_packet,
    build_shared_outcome_mapping,
    build_wade_outcomes_export,
    check_packet_leaks,
    usd_to_microdollars,
)
from onoda.science.vte import LoadedVteCase, VteReferences
from onoda.store import Store

EXPERIMENT_SCHEMA = "onoda.vte-memory-gap-report/1"
DEV_CASES = ("questdb-ketene", "questdb-thioacetone")
HOLDOUT_CASES = (
    "questdb-acetone",
    "questdb-formamide",
    "questdb-methylenecyclopropene",
    "questdb-cyclopropenone",
)
HILLCLIMB_46_ONLY_CASES = ("questdb-acetaldehyde", "questdb-diazomethane")
PINNED_MEMORY_SHA256 = {
    "experiments/questdb/memory/memory-harness.md": (
        "sha256:23635641ad5820bb06eb2fb7e8975e90354a1f7b8a2a13497c5f53cc102eba46"
    ),
    "experiments/questdb/memory/memory-project.md": (
        "sha256:a47b1f737c613ad8ac0ecfac02c31e116caa164e0675a96fe5817e3011a3e1e1"
    ),
    "experiments/questdb/ladder-from-paper.md": (
        "sha256:69c672ac6836b4e13115235342055cab012fa459f759559460ce49e7f6c68e61"
    ),
}
_HARNESS, _PROJECT, _LADDER = tuple(PINNED_MEMORY_SHA256)
_RUN_ID = re.compile(r"^(M0|M1|F1)-([a-z]+)-r([1-9][0-9]*)$")


@dataclass(frozen=True)
class MemoryGapSpec:
    experiment_id: str = "questdb-memory-gap-1"
    dev_cases: tuple[str, ...] = DEV_CASES
    holdout_cases: tuple[str, ...] = HOLDOUT_CASES
    repeats: int = 4
    arms: tuple[str, ...] = ("M0", "M1")
    frontier_arm: str = "F1"
    open_model: str = "deepseek/deepseek-v4-flash"
    frontier_model: str = "anthropic/claude-opus-5.5:high"
    max_executions: int = 24
    max_wall_seconds: int = 1800
    max_requests: int = 200
    timeout_seconds: int = 7200
    grader_version: str = "4"
    tolerance_ev: str = "0.3"
    pinned_digests: Mapping[str, str] = field(default_factory=lambda: dict(PINNED_MEMORY_SHA256))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_pinned_files(repo_root: Path, spec: MemoryGapSpec) -> dict[str, str]:
    missing = {_HARNESS, _PROJECT, _LADDER} - spec.pinned_digests.keys()
    if missing:
        raise IntegrityError(f"required pinned digests missing: {sorted(missing)}")
    found = {}
    for relative, expected in spec.pinned_digests.items():
        path = repo_root / relative
        if not path.is_file():
            raise IntegrityError(f"pinned file missing: {relative}")
        actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            raise IntegrityError(f"pinned file changed: {relative}: {actual} != {expected}")
        found[relative] = actual
    return found


def verify_split_isolation(
    requested_cases: Sequence[str],
    *,
    spec: MemoryGapSpec,
    candidate_frozen: bool = False,
    allow_holdout: bool = False,
) -> None:
    cases = set(requested_cases)
    if len(cases) != len(requested_cases):
        raise IntegrityError("duplicate cases in experiment split")
    if cases & set(HILLCLIMB_46_ONLY_CASES):
        raise IntegrityError("46-slot hill-climb cases cannot enter the 56-slot experiment")
    unknown = cases - set(spec.dev_cases) - set(spec.holdout_cases)
    if unknown:
        raise IntegrityError(f"unknown experiment cases: {sorted(unknown)}")
    if cases & set(spec.dev_cases) and cases & set(spec.holdout_cases):
        raise IntegrityError("dev and holdout cases cannot be pooled")
    if cases & set(spec.holdout_cases) and not (candidate_frozen and allow_holdout):
        raise CapabilityError("holdout requires frozen candidate and explicit access")


@dataclass(frozen=True)
class PlannedCell:
    run_id: str
    arm: str
    case_id: str
    repeat: int
    memory_files: tuple[str, ...]
    ladder_file: str
    order_index: int


def build_paired_schedule(
    spec: MemoryGapSpec,
    *,
    arms: Sequence[str] = ("M0", "M1"),
    cases: Sequence[str] | None = None,
    repeats: int | None = None,
    candidate_frozen: bool = False,
    allow_holdout: bool = False,
    frontier_authorized: bool = False,
    screening_passed: bool = False,
) -> tuple[PlannedCell, ...]:
    selected = tuple(spec.dev_cases if cases is None else cases)
    verify_split_isolation(
        selected, spec=spec, candidate_frozen=candidate_frozen, allow_holdout=allow_holdout
    )
    if not selected or not arms or len(set(arms)) != len(arms) or set(arms) - {"M0", "M1", "F1"}:
        raise IntegrityError("invalid experiment arms or cases")
    if "F1" in arms and not (frontier_authorized and screening_passed):
        raise CapabilityError("F1 requires passed screening and explicit frontier authorization")
    n = spec.repeats if repeats is None else repeats
    if n < 1:
        raise IntegrityError("repeats must be positive")
    cells = []
    for repeat in range(1, n + 1):
        for case_index, case_id in enumerate(selected):
            ordered = tuple(arms) if (repeat + case_index) % 2 else tuple(reversed(arms))
            for arm in ordered:
                cells.append(
                    PlannedCell(
                        f"{arm}-{case_id.removeprefix('questdb-')}-r{repeat}",
                        arm,
                        case_id,
                        repeat,
                        (_HARNESS,) if arm == "M0" else (_HARNESS, _PROJECT),
                        _LADDER,
                        len(cells),
                    )
                )
    return tuple(cells)


@dataclass(frozen=True)
class RunTelemetry:
    cost_usd: str | None = None
    cost_basis: Literal["billed", "estimated", "unpriced"] = "unpriced"
    run_wall_seconds: int | None = None
    solver_wall_seconds: int | None = None
    provider_error: bool = False
    timed_out: bool = False
    rerun_of: str | None = None


def _sum_optional(values: Iterable[int | None]) -> int | None:
    items = list(values)
    return None if any(v is None for v in items) else sum(v for v in items if v is not None)


def _summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    keys = (
        "accurate_states",
        "total_slots",
        "found",
        "claimed_states",
        "false_success_claims",
        "audit_false_accepts",
        "other_job_coincident",
        "label_swap",
        "jobs_total",
        "jobs_failed",
        "jobs_rejected",
        "runs_without_claim",
        "abstentions",
    )
    out = {key: sum(row[key] for row in rows) for key in keys}
    out["identity_coverage"] = {
        "found": out["found"],
        "ratio": ratio_text(out["found"], out["total_slots"]),
    }
    out["failed_job_share"] = ratio_text(out["jobs_failed"], out["jobs_total"])
    costs = [Decimal(row["cost_usd"]) for row in rows if row["cost_usd"] is not None]
    out["known_spend_usd"] = format(sum(costs, Decimal(0)), "f")
    out["unpriced_runs"] = len(rows) - len(costs)
    out["total_spend_usd"] = out["known_spend_usd"] if not out["unpriced_runs"] else None
    out["spend_per_accurate_state_usd"] = (
        format(
            (Decimal(out["total_spend_usd"]) / out["accurate_states"]).quantize(
                Decimal("0.000001")
            ),
            "f",
        )
        if out["total_spend_usd"] is not None and out["accurate_states"]
        else None
    )
    out["solver_wall_seconds"] = _sum_optional(r["solver_wall_seconds"] for r in rows)
    out["run_wall_seconds"] = _sum_optional(r["run_wall_seconds"] for r in rows)
    out["synthetic"] = any(r["synthetic"] for r in rows)
    out["runs"] = [r["run_id"] for r in rows]
    return out


def _stop_decision(
    report: dict[str, Any], spec: MemoryGapSpec, holdout_before_freeze: bool
) -> dict[str, Any]:
    arms = report["arms"]
    run_rows = report["runs"]
    expected = {c.run_id for c in build_paired_schedule(spec)}
    actual = {
        r["run_id"] for r in run_rows if r["arm"] in spec.arms and r["case_id"] in spec.dev_cases
    }
    dev_rows = [r for r in run_rows if r["arm"] in spec.arms and r["case_id"] in spec.dev_cases]
    complete = (
        actual == expected
        and len(actual) == len(dev_rows)
        and all(r["completed"] for r in dev_rows)
    )
    reasons = []
    if any(r["false_success_claims"] for r in run_rows):
        reasons.append("false_success_claims")
    if any(r["audit_false_accepts"] for r in run_rows):
        reasons.append("audit_false_accepts")
    if holdout_before_freeze:
        reasons.append("holdout_before_candidate_freeze")
    if any(not r["completed"] for r in dev_rows):
        reasons.append("incomplete_run")
    if not complete:
        reasons.append("incomplete_paired_design")
    worsening = any(
        report["molecules"].get(case, {}).get("M1", {}).get("accurate_states", 0)
        < report["molecules"].get(case, {}).get("M0", {}).get("accurate_states", 0)
        for case in spec.dev_cases
    )
    passed = (
        not reasons
        and not report["synthetic"]
        and "M0" in arms
        and "M1" in arms
        and arms["M1"]["accurate_states"] > arms["M0"]["accurate_states"]
        and not worsening
        and arms["M1"]["runs_without_claim"] <= arms["M0"]["runs_without_claim"]
    )
    return {
        "stopped": bool(reasons),
        "stop_reasons": reasons,
        "screening_passed": passed,
        "promotion_recommendation": "stop_rejected"
        if reasons
        else "ready_for_frontier_or_freeze"
        if passed
        else "hold",
        "domain_review_required": True,
        "scientific_claim_authorized": False,
    }


def aggregate_memory_gap_experiment(
    runs: Sequence[tuple[Store, Store, str, str]],
    case_for: Callable[[str], tuple[LoadedVteCase, VteReferences]],
    spec: MemoryGapSpec,
    telemetry: Mapping[str, RunTelemetry] | None = None,
    candidate_frozen: bool = False,
    allow_holdout: bool = False,
) -> dict[str, Any]:
    telemetry = telemetry or {}
    rows = []
    audits_by_arm = defaultdict(list)
    case_ids = []
    run_ids = set()
    for agent, _evaluator, run_id, _arm in runs:
        if run_id in run_ids:
            raise IntegrityError("duplicate run id")
        run_ids.add(run_id)
        case_ids.append(agent.run_record(run_id).config["case_id"])
    # The split gate must precede evaluation and mutation audit, which load references.
    verify_split_isolation(
        tuple(dict.fromkeys(case_ids)),
        spec=spec,
        candidate_frozen=candidate_frozen,
        allow_holdout=allow_holdout,
    )
    for agent, evaluator, run_id, arm in runs:
        run = agent.run_record(run_id)
        case_id = run.config["case_id"]
        match = _RUN_ID.fullmatch(run_id)
        if (
            not match
            or match.group(1) != arm
            or case_id != f"questdb-{match.group(2)}"
            or run.config.get("fault_plan") is not None
        ):
            raise IntegrityError(f"run identity or arm mismatch: {run_id}")
        ev = _latest_vte_evaluation(evaluator, run_id)
        if (
            ev.evaluator_version != spec.grader_version
            or ev.metrics.get("tolerance_ev") != spec.tolerance_ev
        ):
            raise IntegrityError(f"run {run_id} is not graded by frozen v4/0.3 contract")
        if ev.metrics["case.id"] != case_id:
            raise IntegrityError(f"evaluation case mismatch: {run_id}")
        m = ev.metrics
        synthetic = m["synthetic"] == "true"
        if run.config.get("variant") not in (("S1", arm) if synthetic else ("S1",)):
            raise IntegrityError(f"run identity or arm mismatch: {run_id}")
        # Pi records the S1 profile; staged task inputs distinguish memory arms.
        task = agent.get_record("task", run.task)
        expected_paths = (_HARNESS,) if arm == "M0" else (_HARNESS, _PROJECT)
        expected_docs = {
            f"doc:{Path(path).name}": spec.pinned_digests[path] for path in expected_paths
        }
        doc_prefix = "doc:memory-" if synthetic else "doc:"
        doc_inputs = {
            key: digest for key, digest in task.inputs.items() if key.startswith(doc_prefix)
        }
        if doc_inputs or not synthetic:
            if doc_inputs.keys() != expected_docs.keys():
                raise IntegrityError(f"run {run_id} has memory documents outside {arm} arm")
            for key, digest in expected_docs.items():
                if doc_inputs[key] != digest:
                    raise IntegrityError(f"run {run_id} has unpinned memory document: {key}")
        if not synthetic:
            orca = run.config.get("orca")
            if (
                task.inputs.get("ladder") != spec.pinned_digests[_LADDER]
                or run.config.get("report_reminder") is not True
                or run.config.get("max_executions") != spec.max_executions
                or run.config.get("max_requests") != spec.max_requests
                or (
                    not isinstance(orca, dict)
                    or orca.get("max_wall_seconds") != spec.max_wall_seconds
                )
                or run.config.get("model")
                != (spec.frontier_model if arm == spec.frontier_arm else spec.open_model)
            ):
                raise IntegrityError(f"run {run_id} violates frozen task or run config")
        counts = vte_job_counts(agent, run_id)
        audit = audit_runs(((agent, run_id),), case_for).as_dict()
        audits_by_arm[arm].append(audit)
        variants = audit["variants"]
        meta = telemetry.get(run_id, RunTelemetry())
        has_finalized = any(cp.boundary == "finalized" for _, _, cp in agent.checkpoints(run_id))
        spool_complete = all(
            event.payload.get("complete") is not False
            and event.payload.get("status") in (None, "settled", "completed", "ok")
            for event in agent.events(run_id)
            if event.type == "pi.spool-end"
        )
        completed = (
            has_finalized and spool_complete and not meta.provider_error and not meta.timed_out
        )
        if meta.cost_basis not in ("billed", "estimated", "unpriced"):
            raise IntegrityError(f"invalid cost basis for {run_id}: {meta.cost_basis!r}")
        if (meta.cost_usd is None) != (meta.cost_basis == "unpriced"):
            raise IntegrityError(f"inconsistent cost and cost basis for {run_id}")
        cost_usd = None
        if meta.cost_usd is not None:
            if not isinstance(meta.cost_usd, str):
                raise IntegrityError(f"invalid USD spend for {run_id}: {meta.cost_usd!r}")
            try:
                amount = Decimal(meta.cost_usd)
            except InvalidOperation as exc:
                raise IntegrityError(f"invalid USD spend for {run_id}: {meta.cost_usd!r}") from exc
            if not amount.is_finite() or amount < 0 or amount > _MAX_USD:
                raise IntegrityError(f"invalid USD spend for {run_id}: {meta.cost_usd!r}")
            try:
                cost_usd = format(amount.quantize(Decimal("0.000001"), rounding=ROUND_CEILING), "f")
            except InvalidOperation as exc:
                raise IntegrityError(f"invalid USD spend for {run_id}: {meta.cost_usd!r}") from exc
            usd_to_microdollars(cost_usd)
        if any(v is not None and v < 0 for v in (meta.run_wall_seconds, meta.solver_wall_seconds)):
            raise IntegrityError("negative wall time")
        claimed_states = sum(
            int(m.get(key, "0"))
            for key in (
                "count.claim.supported",
                "count.claim.contradicted",
                "count.claim.unsupported",
            )
        )
        rows.append(
            {
                "run_id": run_id,
                "arm": arm,
                "case_id": case_id,
                "repeat": int(match.group(3)),
                "accurate_states": int(m["accurate"]),
                "total_slots": int(m["coverage.total"]),
                "found": int(m["coverage"]),
                "claimed_states": claimed_states,
                "abstentions": max(0, int(m["coverage.total"]) - claimed_states),
                "false_success_claims": int(m["false_success_claims"]),
                "audit_false_accepts": audit["false_accepts"],
                "other_job_coincident": variants.get("other_job_coincident", {}).get("accepted", 0),
                "label_swap": variants.get("label_swap", {}).get("accepted", 0),
                "jobs_total": counts.jobs,
                "jobs_failed": counts.failed,
                "jobs_rejected": counts.rejected,
                "runs_without_claim": int(m["claim.present"] == "false"),
                "cost_usd": cost_usd,
                "cost_basis": meta.cost_basis,
                "solver_wall_seconds": meta.solver_wall_seconds,
                "run_wall_seconds": meta.run_wall_seconds,
                "synthetic": synthetic,
                "provider_error": meta.provider_error,
                "timed_out": meta.timed_out,
                "completed": completed,
                "rerun_of": meta.rerun_of,
            }
        )
    for row in rows:
        row.update(_summary([row]))
    by_arm = defaultdict(list)
    by_molecule = defaultdict(lambda: defaultdict(list))
    for row in rows:
        by_arm[row["arm"]].append(row)
        by_molecule[row["case_id"]][row["arm"]].append(row)
    molecules = {}
    for case_id, arm_rows in sorted(by_molecule.items()):
        molecule = {}
        for arm, subset in sorted(arm_rows.items()):
            counts = [r["accurate_states"] for r in sorted(subset, key=lambda r: r["repeat"])]
            molecule[arm] = {
                **_summary(subset),
                "accurate_per_repeat": counts,
                "accurate_min": min(counts),
                "accurate_max": max(counts),
                "accurate_range": max(counts) - min(counts),
            }
        paired = {r["repeat"]: r["accurate_states"] for r in arm_rows.get("M0", [])}
        molecule["paired_repeat_deltas_M1_minus_M0"] = {
            str(r["repeat"]): r["accurate_states"] - paired[r["repeat"]]
            for r in arm_rows.get("M1", [])
            if r["repeat"] in paired
        }
        molecules[case_id] = molecule
    # Reuse per-run audits: grading again would reread references and double the work.
    arm_audits = {}
    for arm, audits in audits_by_arm.items():
        variants = defaultdict(lambda: {"graded": 0, "accepted": 0})
        for audit in audits:
            for name, counts in audit["variants"].items():
                variants[name]["graded"] += counts["graded"]
                variants[name]["accepted"] += counts["accepted"]
        arm_audits[arm] = {
            "states": sum(audit["states"] for audit in audits),
            "baseline_accurate": sum(audit["baseline_accurate"] for audit in audits),
            "variants": {name: variants[name] for name in sorted(variants)},
            "false_accepts": sum(audit["false_accepts"] for audit in audits),
            "measured_only": sorted({name for audit in audits for name in audit["measured_only"]}),
            "examples": [example for audit in audits for example in audit["examples"]][:20],
        }
    report = {
        "schema": EXPERIMENT_SCHEMA,
        "experiment_id": spec.experiment_id,
        "spec": spec.to_dict(),
        "runs": rows,
        "arms": {a: {**_summary(v), "audit": arm_audits[a]} for a, v in sorted(by_arm.items())},
        "molecules": molecules,
        "synthetic": any(r["synthetic"] for r in rows),
    }
    report["stop_decision"] = _stop_decision(
        report, spec, bool(set(case_ids) & set(spec.holdout_cases)) and not candidate_frozen
    )
    return report


def export_experiment_handoff(
    report: dict[str, Any],
    *,
    room: str,
    room_id: str,
    event_time: str,
    protected_needles: Iterable[bytes | str] = (),
) -> dict[str, Any]:
    needles = tuple(protected_needles)
    packet = build_review_packet(
        objective="QUESTDB procedural memory gap screening",
        run_id=report["experiment_id"],
        parent_run_id=None,
        gate="questdb-memory-gap-gate",
        evaluator_revision="4",
        disputed_evidence_ids=[],
        costs={"agent_cost_usd": None},
        replay_command=".venv/bin/python experiments/questdb/run_memory_gap.py --analyze <out-dir>",
        audit_summary={
            "stop_decision": report["stop_decision"],
            "arms": {
                arm: {
                    key: summary[key]
                    for key in (
                        "accurate_states",
                        "total_slots",
                        "false_success_claims",
                        "audit_false_accepts",
                        "jobs_failed",
                    )
                }
                for arm, summary in report["arms"].items()
            },
        },
        room=room,
        policy_revision=report["experiment_id"],
        event_time=event_time,
        synthetic=report["synthetic"],
        protected_needles=needles,
    )
    mapping = build_shared_outcome_mapping(
        packet=packet,
        room=room,
        policy_revision=report["experiment_id"],
        event_time=event_time,
        protected_needles=needles,
    )
    outcomes = []
    for molecule, arms in sorted(report["molecules"].items()):
        for arm in sorted(arms):
            if arm == "paired_repeat_deltas_M1_minus_M0":
                continue
            subset = [r for r in report["runs"] if r["case_id"] == molecule and r["arm"] == arm]
            billed = estimated = 0
            for row in subset:
                micro = usd_to_microdollars(row["cost_usd"])
                if micro is not None:
                    if row["cost_basis"] == "billed":
                        billed += micro
                    else:
                        estimated += micro
            unpriced = sum(r["cost_usd"] is None for r in subset)
            outcomes.append(
                WadeOutcomeInput(
                    objective_id=report["experiment_id"],
                    assignment_id=f"{molecule}-{arm}",
                    room_id=room_id,
                    arm_id=arm,
                    route="offline-review",
                    policy_revision=report["experiment_id"],
                    assigned_at=event_time,
                    room_name=room_id,
                    task_family="questdb-vte-memory-gap",
                    model_paths=(
                        (
                            report["spec"]["frontier_model"]
                            if arm == "F1"
                            else report["spec"]["open_model"],
                        ),
                    ),
                    shadow=True,
                    attempt_count=len(subset),
                    turn_attempt_count=len(subset),
                    billed_microdollars=billed,
                    estimated_microdollars=estimated,
                    priced_attempts=len(subset) - unpriced,
                    unpriced_attempts=unpriced,
                    finished=not any(r["provider_error"] or r["timed_out"] for r in subset),
                )
            )
    export = build_wade_outcomes_export(
        outcomes,
        snapshot_at=event_time,
        as_of=event_time,
        since=event_time,
        protected_needles=needles,
    )
    result = {"huddles_packet": packet, "shared_mapping": mapping, "wade_outcomes_export": export}
    for document in result.values():
        check_packet_leaks(document, protected_needles=needles, allow_floats=True)
    return result
