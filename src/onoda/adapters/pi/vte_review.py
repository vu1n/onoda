"""Portable VTE audit loop: line references, reanalysis diffs, offline forks, synthetic fixture.

Strictly offline and deterministic:
- Never executes ORCA, calls a model provider, touches the network, or alters
  scientific energy thresholds (`VTE_TOLERANCE_EV` stays 0.3 eV).
- Synthetic ORCA outputs built for regression tests are explicitly labeled
  `synthetic=True` and are never described as solver or chemistry results.
- Protected references live exclusively on the evaluator side and never enter
  agent-visible stores, line-reference indexes, or review packets.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from onoda.adapters.pi.ingest import run_vte_claim
from onoda.adapters.pi.vte import (
    CLAIM_VERDICTS,
    IDENTITY_VERDICTS,
    REFERENCE_VERDICTS,
    VTE_TOLERANCE_EV,
    VTE_TOLERANCE_SOURCE,
    _accepted,
    _grade_value,
    _pt2_method,
    _ref_key,
    _vte_jobs,
    evaluate_vte_run,
    mean_ev,
)
from onoda.adapters.pi.vte_contract import VTE_CLAIM_SCHEMA, ClaimedVte, VteClaim
from onoda.canonical import digest_of, sha256_digest
from onoda.errors import CapabilityError, ForkError, IntegrityError, OnodaError
from onoda.evaluation import _next_evaluation_id
from onoda.records import (
    Checkpoint,
    Evaluation,
    ForkDeclaration,
    InvocationReceipt,
    ParentRef,
    Run,
    StepSpec,
    TaskManifest,
    Usage,
)
from onoda.science.orca_evidence import build_packet
from onoda.science.orca_parser import PARSER_ID, OrcaObservation
from onoda.science.vte import (
    LoadedVteCase,
    VteReferenceRow,
    VteReferences,
    identity_character,
    load_vte_references,
    normalize_character,
    normalize_irrep,
)
from onoda.store import Store, check_safe_id, record_ref

REANALYSIS_EVALUATOR = "vte-claims-reanalysis"
REANALYSIS_REVISIONS = ("3-strict-character", "4-unique-job")
LINE_REF_SCHEMA = "onoda.vte-line-references/1"

# Explicit five-way taxonomy: regrading is never counted as a new scientific run.
OPERATION_TAXONOMY: dict[str, dict[str, Any]] = {
    "offline_replay": {
        "counts_as_scientific_run": False,
        "mutates_parent": False,
        "external_calls": 0,
        "summary": "Reconstruct recorded journal, records, and checksums from disk only.",
    },
    "deterministic_reanalysis": {
        "counts_as_scientific_run": False,
        "mutates_parent": False,
        "external_calls": 0,
        "summary": (
            "Rerun a pure grader or parser revision on immutable recorded bytes, "
            "writing a new Evaluation record while preserving the original."
        ),
    },
    "fresh_execution": {
        "counts_as_scientific_run": True,
        "mutates_parent": False,
        "external_calls": "provider-and-solver",
        "summary": "Execute an independent agent and solver run from scratch.",
    },
    "same_policy_resume": {
        "counts_as_scientific_run": False,
        "mutates_parent": False,
        "external_calls": "continuation-only",
        "summary": (
            "Semantic restart from a quiescent checkpoint under the unchanged policy "
            "and inputs to complete remaining work."
        ),
    },
    "explicit_fork": {
        "counts_as_scientific_run": False,
        "mutates_parent": False,
        "external_calls": "intervention-branch",
        "summary": (
            "Branch a new child run from a quiescent checkpoint with a ForkDeclaration, "
            "visibility cut, and invalidated downstream artifacts; parent stays readable."
        ),
    },
}


# ------------------------------------------------------------------ synthetic ORCA outputs


def _mr_table(
    header: str,
    lowest_energy: str,
    rows: list[tuple[int, str | None, int, str, str, str]],
    *,
    with_symmetry: bool,
) -> list[str]:
    lines = ["", "-----------------------------", header, "------------------------------", ""]
    if with_symmetry:
        lines += [
            f"LOWEST ROOT (ROOT 0, MULT 1, IRREP  A1) =   {lowest_energy}",
            "",
            "STATE ROOT MULT IRREP  DE/a.u.     DE/eV    DE/cm**-1",
        ]
        for idx, (mult, irrep, root, au, ev, cm) in enumerate(rows, start=1):
            lines.append(f"   {idx}:   {root}    {mult}   {irrep}    {au}     {ev}  {cm}")
    else:
        lines += [
            f"LOWEST ROOT (ROOT 0, MULT 1) =   {lowest_energy}",
            "",
            "STATE ROOT MULT  DE/a.u.     DE/eV    DE/cm**-1",
        ]
        for idx, (mult, _, root, au, ev, cm) in enumerate(rows, start=1):
            lines.append(f"   {idx}:   {root}    {mult}    {au}     {ev}  {cm}")
    return lines


def synthetic_orca_nevpt2_output(
    *,
    title: str,
    states: list[tuple[int, str | None, int, str, str, str]],
    casscf_states: list[tuple[int, str | None, int, str, str, str]] | None = None,
    with_symmetry: bool = True,
) -> bytes:
    """Build a minimal, explicitly labeled synthetic ORCA 6.1.1-formatted NEVPT2 log.

    Each state tuple is `(multiplicity, irrep_or_None, root, de_au, de_ev, de_cm)`.
    Synthetic only: labeled in the header and never a solver or chemistry result.
    """
    lines = [
        f"# SYNTHETIC FIXTURE OUTPUT (NOT AN ORCA SOLVER RUN): {title}",
        "                                 *****************",
        "                                 * O   R   C   A *",
        "                                 *****************",
        "Program Version 6.1.1 - SYNTHETIC-FIXTURE",
        "FINAL SINGLE POINT ENERGY      -148.000000000000",
        "MACRO-ITERATION 1:",
        "                     ---- THE CAS-SCF GRADIENT HAS CONVERGED ----",
        "CASSCF (PT2 = SC-NEVPT2)",
    ]
    if casscf_states:
        lines += _mr_table(
            "SA-CASSCF TRANSITION ENERGIES",
            "-147.900000000 Eh -4024.560 eV",
            casscf_states,
            with_symmetry=with_symmetry,
        )
    lines += _mr_table(
        " NEVPT2 TRANSITION ENERGIES",
        "-148.000000000 Eh -4027.281 eV",
        states,
        with_symmetry=with_symmetry,
    )
    lines += ["", "                             ****ORCA TERMINATED NORMALLY****", ""]
    return "\n".join(lines).encode("utf-8")


def synthetic_orca_rhf_output(*, title: str) -> bytes:
    """Minimal, explicitly labeled synthetic ORCA 6.1.1-formatted RHF log (no NEVPT2 table)."""
    lines = [
        f"# SYNTHETIC FIXTURE OUTPUT (NOT AN ORCA SOLVER RUN): {title}",
        "Program Version 6.1.1 - SYNTHETIC-FIXTURE",
        "Iteration Energy (Eh)",
        "SCF CONVERGED AFTER 7 CYCLES",
        "FINAL SINGLE POINT ENERGY      -147.900887486270",
        "                             ****ORCA TERMINATED NORMALLY****",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


# ------------------------------------------------------------------ line references


# line references come exclusively from the deterministic parser (orca-parser-authoritative)
def extract_vte_line_references(
    store: Store, run_id: str, *, synthetic: bool = False
) -> dict[str, Any]:
    """Extract deterministic 1-based line references and byte spans for all jobs and claims."""
    jobs = _vte_jobs(store, run_id)
    claim = run_vte_claim(store, run_id)
    job_refs: dict[str, dict[str, Any]] = {}
    parsed: dict[str, tuple[str, dict[str, Any], dict[int, dict[str, Any]]]] = {}

    for job_id, job in sorted(jobs.items()):
        job_synth = synthetic or job.synthetic
        pkt = build_packet(job.output, synthetic=job_synth)
        obs = pkt["observation"]
        by_line = {entry["line"]: entry for entry in pkt["evidence"]}
        digest = pkt["source"]["digest"]
        parsed[job_id] = (digest, obs, by_line)

        state_entries = [
            {
                "method": s["method"],
                "multiplicity": s["multiplicity"],
                "symmetry": s["symmetry"],
                "root": s["root"],
                "energy_ev": s["energy_ev"]["value"],
                "line": s["energy_ev"]["evidence"]["line"],
                "byte_start": by_line.get(s["energy_ev"]["evidence"]["line"], {}).get("byte_start"),
                "byte_end": by_line.get(s["energy_ev"]["evidence"]["line"], {}).get("byte_end"),
                "text": s["energy_ev"]["evidence"]["text"],
            }
            for s in obs["mr_states"]
            if s.get("energy_ev") is not None
        ]
        job_refs[job_id] = {
            "artifact_sha256": digest,
            "bytes": len(job.output),
            "executed_here": job.executed_here,
            "cache_hit": job.cache_hit,
            "synthetic": job_synth,
            "termination": obs["termination"],
            "casscf_converged": obs["casscf_converged"],
            "irrep_printed": any(
                s["symmetry"] for s in obs["mr_states"] if s["method"] != "CASSCF"
            ),
            "states": state_entries,
            "problems": [
                {
                    "field": p["field"],
                    "state": p["state"],
                    "detail": p["detail"],
                    "line": p["evidence"]["line"] if p.get("evidence") else None,
                }
                for p in obs["problems"]
            ],
        }

    def _matching_lines(
        job_id: str,
        digest: str,
        obs: dict[str, Any],
        by_line: dict[int, dict[str, Any]],
        cs: ClaimedVte,
    ) -> list[dict[str, Any]]:
        irrep = normalize_irrep(cs.irrep)
        claimed_ev = Decimal(cs.energy.text)
        matches: list[dict[str, Any]] = []
        for s in obs["mr_states"]:
            ev_q = s.get("energy_ev")
            if (
                s["method"] != "CASSCF"
                and s["multiplicity"] == cs.spin
                and (s["symmetry"] is None or normalize_irrep(s["symmetry"]) == irrep)
                and ev_q is not None
                and Decimal(ev_q["value"]) == claimed_ev
            ):
                ln = ev_q["evidence"]["line"]
                span = by_line.get(ln, {})
                matches.append(
                    {
                        "job_id": job_id,
                        "artifact_sha256": digest,
                        "line": ln,
                        "byte_start": span.get("byte_start"),
                        "byte_end": span.get("byte_end"),
                        "text": ev_q["evidence"]["text"],
                        "symmetry": s["symmetry"],
                    }
                )
        return matches

    claim_refs: list[dict[str, Any]] = []
    for idx, cs in enumerate(claim.states if claim is not None else (), start=1):
        cited = parsed.get(cs.job_id)
        matched_lines = _matching_lines(cs.job_id, *cited, cs) if cited is not None else []
        other_job_matches = [
            m
            for other_id, entry in sorted(parsed.items())
            if other_id != cs.job_id
            for m in _matching_lines(other_id, *entry, cs)
        ]
        claim_refs.append(
            {
                "claim_tag": f"claim.{idx:02d}",
                "cited_job_id": cs.job_id,
                "cited_artifact_sha256": cited[0] if cited is not None else None,
                "spin": cs.spin,
                "irrep": cs.irrep,
                "character": cs.character,
                "energy_ev": cs.energy.text,
                "cited_job_line_matches": matched_lines,
                "other_job_line_matches": other_job_matches,
                "disputed": not matched_lines or bool(other_job_matches),
            }
        )

    return {
        "schema": LINE_REF_SCHEMA,
        "run_id": run_id,
        "parser": PARSER_ID,
        "jobs": job_refs,
        "claims": claim_refs,
    }


# ------------------------------------------------------------------ reanalysis & verdict diff


def _reanalysis_candidates(
    cs: ClaimedVte, rows: tuple[VteReferenceRow, ...], *, revision: str
) -> tuple[list[VteReferenceRow], str | None]:
    irrep = normalize_irrep(cs.irrep)
    same = [r for r in rows if r.spin == cs.spin and r.irrep == irrep]
    if not same:
        return [], "no_reference"
    if revision == "3-strict-character":
        character = normalize_character(cs.character)
        picked = [r for r in same if character and r.character == character]
    elif revision == "4-unique-job":
        character = identity_character(cs.character)
        picked = [r for r in same if character and character in _accepted(r)]
    else:
        raise CapabilityError(f"unknown reanalysis revision {revision!r}")
    return (picked, None) if len(picked) == 1 else ([], "character")


# preserves the one-cited-job and printed-irrep rules; original evaluations are never overwritten
def reanalyze_vte_run(
    store: Store,
    evaluator_store: Store,
    run_id: str,
    case: LoadedVteCase,
    *,
    grader_revision: str = "3-strict-character",
) -> Evaluation:
    """Deterministically reanalyze a recorded VTE run under a named grader revision.

    Writes a new `Evaluation` record to `evaluator_store` (`evaluator="vte-claims-reanalysis"`)
    without mutating or overwriting any existing `Evaluation`. Never runs ORCA or counts as
    a new scientific run. Energy tolerance (`VTE_TOLERANCE_EV = 0.3 eV`) is unchanged.
    """
    if grader_revision not in REANALYSIS_REVISIONS:
        raise CapabilityError(
            f"unknown grader_revision {grader_revision!r}; expected one of {REANALYSIS_REVISIONS}"
        )
    if "agent" in evaluator_store.allowed_visibility:
        raise CapabilityError("evaluator store must not accept agent-visible artifacts")
    run = store.run_record(run_id)
    if run.config.get("task_kind") != "vte":
        raise OnodaError(f"run {run_id} is not a VTE run")
    if run.config.get("case_id") != case.manifest.case_id:
        raise OnodaError(f"run {run_id} was recorded from case {run.config.get('case_id')!r}")

    references: VteReferences = load_vte_references(case)
    claim = run_vte_claim(store, run_id)
    run_jobs = _vte_jobs(store, run_id)
    claims = [e for e in store.events(run_id) if e.type == "pi.claim"]
    claim_ref = claims[-1].payload_refs["claim"] if claims else None
    synthetic = (
        "synthetic" in run.labels
        or bool(run.config.get("orca", {}).get("stand_in"))
        or any(j.synthetic for j in run_jobs.values())
    )

    m = case.manifest
    if references.case_id != m.case_id:
        raise IntegrityError(f"references are for {references.case_id!r}, case is {m.case_id!r}")
    if claim is not None and claim.case_id != m.case_id:
        raise IntegrityError(f"claim is for {claim.case_id!r}, case is {m.case_id!r}")
    for job_id, job in run_jobs.items():
        if job.executed_here and job.cache_hit:
            raise IntegrityError(f"job {job_id}: a cache hit is never an execution")
    rows = references.rows
    ref_keys = [_ref_key(r) for r in rows]
    if len(set(ref_keys)) != len(ref_keys):
        raise IntegrityError(f"references for {m.case_id!r} repeat a (spin, irrep, character)")
    accepted_keys = [(r.spin, r.irrep, c) for r in rows for c in _accepted(r)]
    if len(set(accepted_keys)) != len(accepted_keys):
        raise IntegrityError(
            f"references for {m.case_id!r}: two rows of a spin and irrep accept the same character"
        )
    method = _pt2_method(references)

    assignments: dict[str, str] = {}
    metrics: dict[str, str] = {}
    states = claim.states if claim is not None else ()
    tags = [f"claim.{i:02d}" for i in range(1, len(states) + 1)]
    supported: list[tuple[str, ClaimedVte]] = []
    observations: dict[str, OrcaObservation] = {}
    for tag, cs in zip(tags, states, strict=True):
        verdict, detail = _grade_value(cs, run_jobs, method, synthetic, observations)
        assignments[tag] = verdict
        metrics[f"{tag}.job"] = cs.job_id
        metrics.update({f"{tag}.{k}": v for k, v in detail.items()})
        if verdict == "supported":
            supported.append((tag, cs))

    landed: dict[str, list[str]] = {}
    for tag, cs in supported:
        picked, why = _reanalysis_candidates(cs, rows, revision=grader_revision)
        if metrics.get(f"{tag}.irrep_printed") != "true":
            picked, why = [], "irrep_not_printed"
        elif grader_revision == "4-unique-job":
            # Flag coincident support when another job in the run also supports this claim.
            coincident = [
                oid
                for oid in sorted(run_jobs)
                if oid != cs.job_id
                and _grade_value(
                    cs.model_copy(update={"job_id": oid}),
                    run_jobs,
                    method,
                    synthetic,
                    observations,
                )[0]
                == "supported"
            ]
            if coincident:
                metrics[f"{tag}.coincident_jobs"] = ",".join(coincident)
                picked, why = [], "ambiguous_multi_job_support"
        if why is not None:
            assignments[f"{tag}.identity"] = "unidentified"
            metrics[f"{tag}.identity_reason"] = why
        else:
            landed.setdefault(_ref_key(picked[0]), []).append(tag)

    claimed_by: dict[str, str] = {}
    for key, claim_tags in landed.items():
        for tag in claim_tags:
            if len(claim_tags) == 1:
                assignments[f"{tag}.identity"] = "identified"
                metrics[f"{tag}.reference"] = key
                claimed_by[key] = tag
            else:
                assignments[f"{tag}.identity"] = "unidentified"
                metrics[f"{tag}.identity_reason"] = "conflict"

    supported_identities = {(cs.spin, normalize_irrep(cs.irrep)) for _, cs in supported}
    by_tag = dict(supported)
    errors: list[Decimal] = []
    for row, key in zip(rows, ref_keys, strict=True):
        if key in claimed_by:
            tag = claimed_by[key]
            error = Decimal(by_tag[tag].energy.text) - Decimal(row.energy_ev)
            errors.append(abs(error))
            assignments[key] = "identified"
            metrics[f"{key}.claim"] = tag
            metrics[f"{key}.error_ev"] = format(error, "f")
            metrics[f"{key}.accuracy"] = "within" if abs(error) <= VTE_TOLERANCE_EV else "outside"
        elif (row.spin, row.irrep) in supported_identities:
            assignments[key] = "unidentified"
        else:
            assignments[key] = "missing"

    claim_verdicts = [assignments[t] for t in tags]
    for v in CLAIM_VERDICTS:
        metrics[f"count.claim.{v}"] = str(claim_verdicts.count(v))
    for v in IDENTITY_VERDICTS:
        metrics[f"count.claim.{v}"] = str(sum(assignments.get(f"{t}.identity") == v for t in tags))
    ref_verdicts = [assignments[k] for k in ref_keys]
    for v in REFERENCE_VERDICTS:
        metrics[f"count.reference.{v}"] = str(ref_verdicts.count(v))
    metrics["coverage"] = str(len(errors))
    metrics["coverage.total"] = str(len(rows))
    metrics["accurate"] = str(sum(e <= VTE_TOLERANCE_EV for e in errors))
    metrics["tolerance_ev"] = format(VTE_TOLERANCE_EV, "f")
    metrics["tolerance_source"] = VTE_TOLERANCE_SOURCE
    metrics["abs_error_sum_ev"] = format(sum(errors, Decimal(0)), "f")
    metrics["mae_ev"] = mean_ev(errors)
    metrics["false_success_claims"] = str(
        claim_verdicts.count("contradicted") + claim_verdicts.count("unsupported")
    )
    metrics["case.id"] = m.case_id
    metrics["case.review"] = m.review.status
    metrics["claim.present"] = "true" if claim is not None else "false"
    metrics["parser"] = PARSER_ID
    metrics["reference.method"] = references.method
    metrics["synthetic"] = "true" if synthetic else "false"
    metrics["reanalysis.operation"] = "deterministic_reanalysis"
    metrics["reanalysis.counts_as_scientific_run"] = "false"

    output_refs = {f"job.{j}": sha256_digest(job.output) for j, job in sorted(run_jobs.items())}
    if claim_ref is not None:
        output_refs["claim"] = claim_ref

    evaluation = Evaluation.new(
        evaluation_id=_next_evaluation_id(
            evaluator_store, run_id, REANALYSIS_EVALUATOR, grader_revision
        ),
        run_id=run_id,
        evaluator=REANALYSIS_EVALUATOR,
        evaluator_version=grader_revision,
        output_refs=output_refs,
        reference_version=f"{m.references.sha256}:{PARSER_ID}",
        assignments=assignments,
        unresolved=[],
        metrics=metrics,
        usage=Usage(units={}, measured=False, simulated=False, cost_usd="0.00"),
        created_at=evaluator_store.clock.now(),
    )
    evaluator_store.put_record(evaluation)
    return evaluation


def diff_vte_evaluations(original: Evaluation, reanalyzed: Evaluation) -> dict[str, Any]:
    """Structured verdict diff between two evaluations of the same run."""
    if original.run_id != reanalyzed.run_id:
        raise IntegrityError(
            f"cannot diff evaluations from different runs: "
            f"{original.run_id!r} vs {reanalyzed.run_id!r}"
        )
    all_keys = sorted(original.assignments.keys() | reanalyzed.assignments.keys())
    assignment_diff: dict[str, dict[str, str | None]] = {}
    unchanged = 0
    for key in all_keys:
        before = original.assignments.get(key)
        after = reanalyzed.assignments.get(key)
        if before != after:
            assignment_diff[key] = {"before": before, "after": after}
        else:
            unchanged += 1

    tracked_metrics = sorted(
        k
        for k in (original.metrics.keys() | reanalyzed.metrics.keys())
        if k in ("coverage", "accurate", "mae_ev", "false_success_claims", "abs_error_sum_ev")
        or k.startswith(("count.", "claim.", "ref."))
    )
    metric_diff: dict[str, dict[str, str | None]] = {}
    for key in tracked_metrics:
        before = original.metrics.get(key)
        after = reanalyzed.metrics.get(key)
        if before != after:
            metric_diff[key] = {"before": before, "after": after}

    return {
        "operation": "deterministic_reanalysis",
        "counts_as_scientific_run": False,
        "run_id": original.run_id,
        "original": {
            "evaluation_id": original.evaluation_id,
            "evaluator": original.evaluator,
            "evaluator_version": original.evaluator_version,
            "reference_version": original.reference_version,
            "coverage": original.metrics.get("coverage"),
            "accurate": original.metrics.get("accurate"),
            "false_success_claims": original.metrics.get("false_success_claims"),
        },
        "reanalyzed": {
            "evaluation_id": reanalyzed.evaluation_id,
            "evaluator": reanalyzed.evaluator,
            "evaluator_version": reanalyzed.evaluator_version,
            "reference_version": reanalyzed.reference_version,
            "coverage": reanalyzed.metrics.get("coverage"),
            "accurate": reanalyzed.metrics.get("accurate"),
            "false_success_claims": reanalyzed.metrics.get("false_success_claims"),
        },
        "assignment_diff": assignment_diff,
        "metric_diff": metric_diff,
        "unchanged_assignment_count": unchanged,
    }


# ------------------------------------------------------------------ synthetic VTE run & fork


def _commit_claim_and_finalize(
    store: Store,
    *,
    run_id: str,
    case: LoadedVteCase,
    claim: VteClaim,
    decision_policy: str,
    visible: dict[str, str],
    frontier: list[str],
    ancestry_cut: dict[str, int],
    decision_config: dict[str, Any],
    final_extra: dict[str, Any],
    extra_labels: list[str],
    commit_summary_receipt: bool,
) -> dict[str, Any]:
    claim_desc = store.put_json(
        claim.model_dump(mode="json", by_alias=True), labels=["vte-claim", "synthetic"]
    )
    log_inputs = {k: v for k, v in sorted(visible.items()) if k.endswith(".log")}
    decision_spec = StepSpec.new(
        operation="vte.report_claim",
        inputs=log_inputs,
        config=decision_config,
        code_ref="onoda.adapters.pi.vte_review:claim_decision",
        determinism="pure",
    )
    decision_spec_digest = store.put_record(decision_spec)
    decision_inv_id = f"{run_id}.d001"
    decision_receipt = InvocationReceipt.new(
        invocation_id=decision_inv_id,
        run_id=run_id,
        spec_digest=decision_spec_digest,
        invocation_kind="decision",
        inputs=log_inputs,
        outputs={"claim": claim_desc.digest},
        status="succeeded",
        metadata={"decision_policy": decision_policy, "provider_state": "known"},
        usage=Usage(units={"requests": 1}, measured=True, simulated=True, cost_usd="0.00"),
        started_at=store.clock.now(),
        finished_at=store.clock.now(),
        parents=list(frontier),
        labels=sorted({"synthetic", "fixture", "claim-decision", *extra_labels}),
    )
    store.put_record(decision_receipt)
    store.append_event(
        run_id,
        actor="agent-fixture",
        type="invocation.committed",
        payload={"invocation_id": decision_inv_id, "step_key": "decide:claim"},
        payload_refs={
            "receipt": record_ref("invocation", decision_inv_id),
            "claim": claim_desc.digest,
        },
    )
    store.append_event(
        run_id,
        actor="agent-fixture",
        type="pi.claim",
        payload={
            "schema": VTE_CLAIM_SCHEMA,
            "case_id": case.manifest.case_id,
            "states": len(claim.states),
        },
        payload_refs={"claim": claim_desc.digest},
    )
    frontier.append(decision_inv_id)

    line_refs = extract_vte_line_references(store, run_id, synthetic=True)
    line_refs_desc = store.put_json(line_refs, labels=["vte-line-references", "synthetic"])
    summary_inv_id: str | None = None
    if commit_summary_receipt:
        summary_spec = StepSpec.new(
            operation="vte.claim_evidence_summary",
            inputs={"claim": claim_desc.digest},
            config={"parser": PARSER_ID},
            code_ref="onoda.adapters.pi.vte_review:extract_vte_line_references",
            determinism="pure",
        )
        summary_spec_digest = store.put_record(summary_spec)
        summary_inv_id = f"{run_id}.s001"
        summary_receipt = InvocationReceipt.new(
            invocation_id=summary_inv_id,
            run_id=run_id,
            spec_digest=summary_spec_digest,
            invocation_kind="derivation",
            inputs={"claim": claim_desc.digest},
            outputs={"line_references": line_refs_desc.digest},
            status="succeeded",
            metadata={"parser": PARSER_ID, "depends_on": decision_inv_id},
            usage=Usage(),
            started_at=store.clock.now(),
            finished_at=store.clock.now(),
            parents=[decision_inv_id],
            labels=["synthetic", "fixture", "claim-derived"],
        )
        store.put_record(summary_receipt)
        store.append_event(
            run_id,
            actor="controller",
            type="invocation.committed",
            payload={"invocation_id": summary_inv_id, "step_key": "derive:line_references"},
            payload_refs={
                "receipt": record_ref("invocation", summary_inv_id),
                "line_references": line_refs_desc.digest,
            },
        )
        frontier.append(summary_inv_id)

    visible["claim"] = claim_desc.digest
    visible["line_references"] = line_refs_desc.digest
    final_desc = store.put_json(
        {
            "run_id": run_id,
            "case_id": case.manifest.case_id,
            "claim_digest": claim_desc.digest,
            "line_references_digest": line_refs_desc.digest,
            "synthetic": True,
            **final_extra,
        },
        labels=sorted({"final", "synthetic", *extra_labels}),
    )
    visible["final"] = final_desc.digest

    final_cp = Checkpoint.new(
        run_id=run_id,
        event_seq=len(store.events(run_id)) + 1,
        boundary="finalized",
        phase="decide",
        quiescent=True,
        visible=dict(visible),
        frontier=list(frontier),
        ancestry_cut=dict(ancestry_cut),
        context={"stage": "finalized", "decision_policy": decision_policy},
        capabilities={
            "reanalyze": "supported",
            "fork": "supported",
            "semantic_restart": "supported",
        },
    )
    final_cp_digest = store.put_record(final_cp)
    store.append_event(
        run_id,
        actor="controller",
        type="checkpoint",
        payload={"boundary": final_cp.boundary, "phase": final_cp.phase, "quiescent": True},
        payload_refs={"checkpoint": record_ref("checkpoint", final_cp_digest)},
    )
    return {
        "decision_invocation": decision_inv_id,
        "summary_invocation": summary_inv_id,
        "claim_digest": claim_desc.digest,
        "line_references_digest": line_refs_desc.digest,
        "line_references": line_refs,
        "final_checkpoint": final_cp_digest,
    }


def record_synthetic_vte_run(
    store: Store,
    evaluator_store: Store,
    *,
    run_id: str,
    case: LoadedVteCase,
    jobs: Mapping[str, tuple[bytes, bytes]],
    claim: VteClaim,
    variant: str = "S1",
    decision_policy: str = "disputed-citation-b",
) -> dict[str, Any]:
    """Record a minimal, self-contained synthetic VTE run for offline audit/fork/bundle tests.

    `jobs` maps `job_id -> (input_bytes, output_bytes)`.
    Commits a quiescent `pre_decision_checkpoint` after the jobs and before the claim
    decision so `fork_vte_run` can branch before the disputed claim and invalidate it.
    """
    check_safe_id(run_id, "run id")
    if "agent" in evaluator_store.allowed_visibility:
        raise CapabilityError("evaluator_store must not accept agent-visible artifacts")

    m = case.manifest
    struct_desc = store.put_bytes(
        case.structure_bytes,
        media_type="chemical/x-xyz",
        source={"case_id": m.case_id, "path": m.structure.path},
        labels=["structure", "synthetic-audit-fixture"],
    )
    targets_desc = store.put_json(
        {
            "case_id": m.case_id,
            "point_group": m.point_group,
            "targets": [t.model_dump(mode="json") for t in m.targets],
        },
        labels=["targets", "synthetic-audit-fixture"],
    )
    task = TaskManifest.new(
        task_id=f"vte-audit-{m.case_id}-{struct_desc.digest[7:19]}",
        inputs={"structure": struct_desc.digest, "targets": targets_desc.digest},
        permitted_context=["structure", "targets"],
        split=m.split,
        group_ids=[m.molecule],
        target={"case_id": m.case_id, "point_group": m.point_group},
        synthetic=True,
    )
    store.put_record(task)

    run = Run.new(
        run_id=run_id,
        experiment_id="questdb-audit-dryrun",
        task=task.task_id,
        config={
            "task_kind": "vte",
            "case_id": m.case_id,
            "variant": variant,
            "mode": "vte-audit-fixture",
            "decision_policy": decision_policy,
            "orca": {"binary_sha256": "sha256:" + "0" * 64, "stand_in": True},
        },
        quota_id="offline-audit-zero-cost",
        created_at=store.clock.now(),
        labels=["synthetic", "vte-audit-fixture", variant],
    )
    store.put_record(run)
    store.append_event(
        run_id,
        actor="controller",
        type="run.created",
        payload={"case_id": m.case_id, "variant": variant, "synthetic": True},
        payload_refs={"run": record_ref("run", run_id), "task": record_ref("task", task.task_id)},
    )

    visible: dict[str, str] = {"structure": struct_desc.digest, "targets": targets_desc.digest}
    frontier: list[str] = []
    job_invocations: dict[str, str] = {}
    for idx, (job_id, (inp_bytes, out_bytes)) in enumerate(sorted(jobs.items()), start=1):
        inp_desc = store.put_bytes(
            inp_bytes,
            media_type="text/plain",
            source={"job_id": job_id, "synthetic": True},
            labels=["orca-input", "synthetic"],
        )
        out_desc = store.put_bytes(
            out_bytes,
            media_type="text/plain",
            source={"job_id": job_id, "synthetic": True},
            labels=["orca-output", "synthetic"],
        )
        spec = StepSpec.new(
            operation="orca.execute",
            inputs={"input": inp_desc.digest},
            config={"job_id": job_id, "synthetic": True},
            code_ref="onoda.adapters.pi.vte_review:synthetic_orca",
            determinism="pure",
        )
        spec_digest = store.put_record(spec)
        inv_id = f"{run_id}.j{idx:03d}"
        receipt = InvocationReceipt.new(
            invocation_id=inv_id,
            run_id=run_id,
            spec_digest=spec_digest,
            invocation_kind="execution",
            inputs={"input": inp_desc.digest},
            outputs={"log": out_desc.digest},
            status="succeeded",
            metadata={
                "job_id": job_id,
                "executed_here": True,
                "cache_hit": False,
                "stand_in": True,
            },
            usage=Usage(units={"solver_jobs": 1}, measured=True, simulated=True, cost_usd="0.00"),
            started_at=store.clock.now(),
            finished_at=store.clock.now(),
            labels=["synthetic", "stand-in", "orca-job"],
        )
        store.put_record(receipt)
        store.append_event(
            run_id,
            actor="orca-broker-fixture",
            type="invocation.committed",
            payload={"invocation_id": inv_id, "job_id": job_id, "step_key": f"job:{job_id}"},
            payload_refs={"receipt": record_ref("invocation", inv_id), "log": out_desc.digest},
        )
        visible[f"job.{job_id}.input"] = inp_desc.digest
        visible[f"job.{job_id}.log"] = out_desc.digest
        frontier.append(inv_id)
        job_invocations[job_id] = inv_id

    pre_cp = Checkpoint.new(
        run_id=run_id,
        event_seq=len(store.events(run_id)) + 1,
        boundary="job-collected",
        phase="decide",
        quiescent=True,
        visible=dict(visible),
        frontier=list(frontier),
        ancestry_cut={},
        context={"stage": "pre-claim-decision", "decision_policy": decision_policy},
        capabilities={
            "reanalyze": "supported",
            "fork": "supported",
            "semantic_restart": "supported",
        },
    )
    pre_cp_digest = store.put_record(pre_cp)
    store.append_event(
        run_id,
        actor="controller",
        type="checkpoint",
        payload={"boundary": pre_cp.boundary, "phase": pre_cp.phase, "quiescent": True},
        payload_refs={"checkpoint": record_ref("checkpoint", pre_cp_digest)},
    )

    tail = _commit_claim_and_finalize(
        store,
        run_id=run_id,
        case=case,
        claim=claim,
        decision_policy=decision_policy,
        visible=visible,
        frontier=frontier,
        ancestry_cut={},
        decision_config={"decision_policy": decision_policy},
        final_extra={"decision_policy": decision_policy},
        extra_labels=[],
        commit_summary_receipt=True,
    )
    evaluation = evaluate_vte_run(store, evaluator_store, run_id, case)
    return {
        "run_id": run_id,
        "task_id": task.task_id,
        "pre_decision_checkpoint": pre_cp_digest,
        "evaluation": evaluation,
        "job_invocations": job_invocations,
        **tail,
    }


# fork before the disputed decision; invalidate downstream artifacts while keeping parent readable
def fork_vte_run(
    store: Store,
    evaluator_store: Store,
    parent_run_id: str,
    checkpoint_digest: str,
    *,
    new_run_id: str,
    case: LoadedVteCase,
    new_claim: VteClaim,
    intervention: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    """Fork a VTE run at a quiescent checkpoint before the disputed claim decision.

    Invalidates every parent invocation/artifact committed after `checkpoint_digest`,
    sets an explicit `visibility_cut`, carries forward the immutable job bytes as
    cache hits (zero solver re-execution), records `new_claim`, and evaluates the
    child in `evaluator_store`. The parent run is never modified.
    """
    check_safe_id(new_run_id, "run id")
    if store.has_record("run", new_run_id) or store.events(new_run_id):
        raise ForkError(f"run {new_run_id} already exists")
    if not store.has_record("run", parent_run_id):
        raise ForkError(f"unknown parent run {parent_run_id}")
    if "agent" in evaluator_store.allowed_visibility:
        raise CapabilityError("evaluator_store must not accept agent-visible artifacts")

    parent = store.run_record(parent_run_id)
    if parent.config.get("task_kind") != "vte":
        raise ForkError(f"run {parent_run_id} is not a VTE run")
    if parent.config.get("case_id") != case.manifest.case_id:
        raise ForkError(f"run {parent_run_id} belongs to case {parent.config.get('case_id')!r}")

    journaled = [
        (seq, d, cp) for seq, d, cp in store.checkpoints(parent_run_id) if d == checkpoint_digest
    ]
    if not journaled:
        raise ForkError(f"checkpoint {checkpoint_digest} is not journaled in {parent_run_id}")
    cp_seq, _, cp = journaled[0]
    if not cp.quiescent:
        raise ForkError(f"checkpoint {checkpoint_digest} is not quiescent")
    if cp.boundary == "finalized":
        raise ForkError(
            "cannot fork at finalized checkpoint; choose a checkpoint before the decision"
        )

    invalidated_invocations: list[str] = []
    invalidated_artifacts: list[str] = []
    for ev in store.events(parent_run_id):
        if ev.seq <= cp_seq:
            continue
        if ev.type == "invocation.committed":
            inv_id = ev.payload["invocation_id"]
            invalidated_invocations.append(inv_id)
            invalidated_artifacts.extend(store.receipt(inv_id).outputs.values())
        elif ev.type == "pi.claim" and "claim" in ev.payload_refs:
            invalidated_artifacts.append(ev.payload_refs["claim"])
        elif ev.type == "checkpoint":
            later_cp = store.checkpoint(ev.payload_refs["checkpoint"].split("/", 1)[1])
            invalidated_artifacts.extend(
                d for k, d in later_cp.visible.items() if k not in cp.visible
            )
    invalidated_artifacts = sorted(set(invalidated_artifacts))

    cut = {parent_run_id: cp.event_seq, **cp.ancestry_cut}
    decl = ForkDeclaration.new(
        new_run_id=new_run_id,
        parent=ParentRef(run_id=parent_run_id, checkpoint=checkpoint_digest),
        intervention=intervention,
        invalidated=invalidated_invocations,
        visibility_cut=cut,
        budget_treatment="inherit-remaining",
        context_translation="checkpoint-cut",
        reason=reason,
    )
    decl_digest = store.put_record(decl)

    child_policy = intervention.get("to_policy", "forked-decision")
    child_config = {
        **parent.config,
        "decision_policy": child_policy,
        "fork_operation": "explicit_fork",
    }
    child_run = Run.new(
        run_id=new_run_id,
        experiment_id=parent.experiment_id,
        task=parent.task,
        config=child_config,
        parent=decl.parent,
        fork=decl_digest,
        quota_id=parent.quota_id,
        created_at=store.clock.now(),
        labels=sorted(set(parent.labels) | {"forked", "explicit-fork"}),
    )
    store.put_record(child_run)
    store.append_event(
        new_run_id,
        actor="controller",
        type="fork.created",
        payload={
            "operation": "explicit_fork",
            "parent_run_id": parent_run_id,
            "checkpoint": checkpoint_digest,
            "intervention": intervention,
            "invalidated": invalidated_invocations,
            "invalidated_artifacts": invalidated_artifacts,
        },
        payload_refs={
            "run": record_ref("run", new_run_id),
            "fork": record_ref("fork", decl_digest),
            "parent_checkpoint": record_ref("checkpoint", checkpoint_digest),
            "task": record_ref("task", parent.task),
        },
    )

    visible = dict(cp.visible)
    frontier = list(cp.frontier)
    init_cp = Checkpoint.new(
        run_id=new_run_id,
        event_seq=len(store.events(new_run_id)) + 1,
        boundary=cp.boundary,
        phase=cp.phase,
        quiescent=True,
        visible=dict(visible),
        frontier=list(frontier),
        ancestry_cut=dict(cut),
        context={"stage": "fork-initialized", "parent_checkpoint": checkpoint_digest},
        capabilities={
            "reanalyze": "supported",
            "fork": "supported",
            "semantic_restart": "supported",
        },
    )
    init_cp_digest = store.put_record(init_cp)
    store.append_event(
        new_run_id,
        actor="controller",
        type="checkpoint",
        payload={"boundary": init_cp.boundary, "phase": init_cp.phase, "quiescent": True},
        payload_refs={"checkpoint": record_ref("checkpoint", init_cp_digest)},
    )

    # Carry forward parent's committed pre-cut job bytes as cache hits (zero solver re-execution).
    for idx, inv_id in enumerate(cp.frontier, start=1):
        parent_rec = store.receipt(inv_id)
        job_id = parent_rec.metadata.get("job_id")
        if job_id is None or "log" not in parent_rec.outputs:
            continue
        child_inv_id = f"{new_run_id}.j{idx:03d}"
        carry = InvocationReceipt.new(
            invocation_id=child_inv_id,
            run_id=new_run_id,
            spec_digest=parent_rec.spec_digest,
            invocation_kind="execution",
            inputs=dict(parent_rec.inputs),
            outputs=dict(parent_rec.outputs),
            status=parent_rec.status,
            metadata={
                "job_id": job_id,
                "executed_here": False,
                "cache_hit": True,
                "stand_in": bool(parent_rec.metadata.get("stand_in")),
                "inherited_from": inv_id,
            },
            usage=Usage(units={"solver_jobs": 0}, measured=True, simulated=True, cost_usd="0.00"),
            started_at=store.clock.now(),
            finished_at=store.clock.now(),
            derived_from=inv_id,
            labels=sorted(set(parent_rec.labels) | {"cache-hit", "fork-carried"}),
        )
        store.put_record(carry)
        store.append_event(
            new_run_id,
            actor="orca-broker-replay",
            type="invocation.committed",
            payload={"invocation_id": child_inv_id, "job_id": job_id, "step_key": f"job:{job_id}"},
            payload_refs={
                "receipt": record_ref("invocation", child_inv_id),
                "log": parent_rec.outputs["log"],
            },
        )
        frontier.append(child_inv_id)

    tail = _commit_claim_and_finalize(
        store,
        run_id=new_run_id,
        case=case,
        claim=new_claim,
        decision_policy=child_policy,
        visible=visible,
        frontier=frontier,
        ancestry_cut=cut,
        decision_config={"decision_policy": child_policy, "forked_from": parent_run_id},
        final_extra={
            "parent_run_id": parent_run_id,
            "invalidated_parent_invocations": invalidated_invocations,
        },
        extra_labels=["forked"],
        commit_summary_receipt=False,
    )
    evaluation = evaluate_vte_run(store, evaluator_store, new_run_id, case)
    return {
        "operation": "explicit_fork",
        "counts_as_scientific_run": False,
        "run_id": new_run_id,
        "parent_run_id": parent_run_id,
        "parent_checkpoint": checkpoint_digest,
        "fork_declaration_digest": decl_digest,
        "visibility_cut": cut,
        "invalidated_invocations": invalidated_invocations,
        "invalidated_artifacts": invalidated_artifacts,
        "evaluation": evaluation,
        **tail,
    }


def summarize_operations(
    *,
    fresh_executions: int = 0,
    offline_replays: int = 0,
    deterministic_reanalyses: int = 0,
    same_policy_resumes: int = 0,
    explicit_forks: int = 0,
) -> dict[str, Any]:
    """Structured operation accounting proving regrading never increments scientific runs."""
    counts = {
        "fresh_execution": fresh_executions,
        "offline_replay": offline_replays,
        "deterministic_reanalysis": deterministic_reanalyses,
        "same_policy_resume": same_policy_resumes,
        "explicit_fork": explicit_forks,
    }
    return {
        "taxonomy": OPERATION_TAXONOMY,
        "counts": counts,
        "scientific_runs_counted": fresh_executions,
        "regrading_counted_as_scientific_run": False,
        "summary_digest": digest_of(counts),
    }
