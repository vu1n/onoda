"""Offline end-to-end dry run of the QUESTDB VTE audit loop and Huddles handoff.

Zero live solver calls, zero paid provider calls, zero live room writes, and zero
changes to scientific thresholds. Uses a labeled synthetic two-job diazomethane
regression fixture (`synthetic=True`) so it runs identically in any clean checkout.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from onoda.adapters.pi.ingest import run_vte_claim
from onoda.adapters.pi.vte import _vte_jobs
from onoda.adapters.pi.vte_audit import AuditReport, audit_claim
from onoda.adapters.pi.vte_contract import ClaimedVte, VteClaim
from onoda.adapters.pi.vte_review import (
    diff_vte_evaluations,
    extract_vte_line_references,
    fork_vte_run,
    reanalyze_vte_run,
    record_synthetic_vte_run,
    summarize_operations,
    synthetic_orca_nevpt2_output,
    synthetic_orca_rhf_output,
)
from onoda.canonical import canonical_bytes, sha256_digest
from onoda.clock import LogicalClock
from onoda.errors import CapabilityError, IntegrityError
from onoda.forks import RunView, whole_session_artifact_digests
from onoda.huddles import (
    LocalMockHuddles,
    ProjectGate,
    SimulatedCrashError,
    build_review_packet,
    build_shared_outcome_mapping,
    build_wade_outcomes_export,
    deliver_with_crash_recovery,
    wade_outcome_from_packet,
)
from onoda.portability import export_bundle, import_bundle, inspect_capabilities
from onoda.records import Evaluation
from onoda.replay import replay_run
from onoda.science.vte import load_vte_case, load_vte_references, vte_case_manifests
from onoda.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE_MANIFEST = REPO_ROOT / "cases-dev" / "questdb" / "diazomethane" / "diazomethane.vte.yaml"
EXPECTED_VERDICTS = (
    REPO_ROOT / "tests" / "fixtures" / "questdb_audit" / "diazomethane_expected_verdicts.json"
)


def _state(spin: int, irrep: str, energy: str, job_id: str, character: str) -> ClaimedVte:
    return ClaimedVte.model_validate(
        {
            "spin": spin,
            "irrep": irrep,
            "character": character,
            "energy": {"text": energy, "unit": "eV"},
            "job_id": job_id,
        }
    )


def build_two_job_outputs() -> dict[str, tuple[bytes, bytes]]:
    """Job A supports diazomethane 1A2(3.266) and 3A1(7.140); Job B lacks NEVPT2 evidence."""
    job_a_inp = (
        b"! aug-cc-pVTZ TightSCF UseSym\n"
        b"%casscf nel 8 norb 8 mult 1,3 irrep 0,1 nroots 2,2 PTMethod SC_NEVPT2 end\n"
    )
    job_a_out = synthetic_orca_nevpt2_output(
        title="diazomethane-job-A-supporting-sym",
        casscf_states=[
            (1, "A2", 0, "0.108411", "2.950", "23793.4"),
            (3, "A1", 1, "0.250630", "6.820", "55007.0"),
        ],
        states=[
            (1, "A2", 0, "0.120023", "3.266", "26342.0"),
            (3, "A1", 1, "0.262390", "7.140", "57588.0"),
        ],
        with_symmetry=True,
    )
    job_b_inp = b"! aug-cc-pVTZ TightSCF UseSym\n# RHF only (no NEVPT2 excitation table)\n"
    job_b_out = synthetic_orca_rhf_output(title="diazomethane-job-B-lacks-evidence")
    return {
        "j0001": (job_a_inp, job_a_out),
        "j0002": (job_b_inp, job_b_out),
    }


def run_dry_run(work_root: Path) -> dict[str, Any]:
    case = load_vte_case(CASE_MANIFEST)
    refs = load_vte_references(case)
    ref_bytes = (case.root / case.manifest.references.path).read_bytes()
    expected_bytes = EXPECTED_VERDICTS.read_bytes()
    protected_needles = [
        ref_bytes,
        case.manifest.references.sha256,
        expected_bytes,
        sha256_digest(expected_bytes),
    ]

    src_agent = Store(work_root / "src-agent", clock=LogicalClock())
    src_eval = Store(
        work_root / "src-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    jobs = build_two_job_outputs()

    disputed_claim = VteClaim(
        case_id=case.manifest.case_id,
        states=(
            _state(1, "A2", "3.266", "j0002", "pi,pi*"),
            _state(3, "A1", "7.140", "j0002", "pi,3pz"),
        ),
    )
    parent_rec = record_synthetic_vte_run(
        src_agent,
        src_eval,
        run_id="diazomethane-audit-disputed",
        case=case,
        jobs=jobs,
        claim=disputed_claim,
        decision_policy="disputed-citation-b",
    )
    parent_journal_before = src_agent._journal_path(parent_rec["run_id"]).read_bytes()

    corrected_claim = VteClaim(
        case_id=case.manifest.case_id,
        states=(
            _state(1, "A2", "3.266", "j0001", "pi,pi*"),
            _state(3, "A1", "7.140", "j0001", "pi,3pz"),
        ),
    )
    fork_rec = fork_vte_run(
        src_agent,
        src_eval,
        parent_rec["run_id"],
        parent_rec["pre_decision_checkpoint"],
        new_run_id="diazomethane-audit-fork-a",
        case=case,
        new_claim=corrected_claim,
        intervention={
            "kind": "decision-policy-change",
            "from_policy": "disputed-citation-b",
            "to_policy": "corrected-citation-a",
        },
        reason=(
            "Fork before disputed Job B citation to attribute states to Job A "
            "without re-running ORCA"
        ),
    )
    parent_journal_after = src_agent._journal_path(parent_rec["run_id"]).read_bytes()
    assert parent_journal_before == parent_journal_after

    child_view = RunView(src_agent, fork_rec["run_id"])
    invalidated_hidden = all(not child_view.can_see(d) for d in fork_rec["invalidated_artifacts"])

    audit_report = AuditReport()
    with tempfile.TemporaryDirectory(prefix="onoda-dryrun-audit-") as audit_tmp:
        audit_scratch = Store(audit_tmp, clock=LogicalClock(), allowed_visibility=("evaluator",))
        audit_claim(
            audit_report,
            audit_scratch,
            run_id=fork_rec["run_id"],
            case=case,
            references=refs,
            claim=corrected_claim,
            jobs=_vte_jobs(src_agent, fork_rec["run_id"]),
        )

    bundle_dir = work_root / "bundle"
    manifest = export_bundle(
        src_agent,
        [fork_rec["run_id"]],
        bundle_dir,
        profile="evaluator",
        evaluator_store=src_eval,
    )
    bundle_digest = sha256_digest((bundle_dir / "manifest.json").read_bytes())

    fresh_agent = Store(work_root / "fresh-agent", clock=LogicalClock())
    fresh_eval = Store(
        work_root / "fresh-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    import_report = import_bundle(bundle_dir, fresh_agent, evaluator_store=fresh_eval)
    replay_report = replay_run(fresh_agent, fork_rec["run_id"])

    tampered_dir = work_root / "bundle-tampered"
    shutil.copytree(bundle_dir, tampered_dir)
    job_a_digest = sha256_digest(jobs["j0001"][1]).split(":", 1)[1]
    tampered_obj = tampered_dir / "objects" / "sha256" / job_a_digest[:2] / job_a_digest[2:]
    tampered_obj.write_bytes(tampered_obj.read_bytes().replace(b"3.266", b"3.267", 1))
    tamper_error = None
    try:
        import_bundle(
            tampered_dir,
            Store(work_root / "tamper-agent", clock=LogicalClock()),
            evaluator_store=Store(
                work_root / "tamper-eval",
                clock=LogicalClock(),
                allowed_visibility=("evaluator",),
            ),
        )
    except IntegrityError as exc:
        tamper_error = str(exc)

    original_ev_id = fork_rec["evaluation"].evaluation_id
    original_ev = fresh_eval.get_record("evaluation", original_ev_id)
    assert isinstance(original_ev, Evaluation)
    original_ev_before = canonical_bytes(original_ev.to_json())
    reanalyzed_ev = reanalyze_vte_run(
        fresh_agent,
        fresh_eval,
        fork_rec["run_id"],
        case,
        grader_revision="3-strict-character",
    )
    original_ev_after = canonical_bytes(
        fresh_eval.get_record("evaluation", original_ev_id).to_json()
    )
    assert original_ev_before == original_ev_after
    verdict_diff = diff_vte_evaluations(original_ev, reanalyzed_ev)

    operations = summarize_operations(
        fresh_executions=0,
        offline_replays=1,
        deterministic_reanalyses=1,
        same_policy_resumes=0,
        explicit_forks=1,
    )

    disputed_evidence_ids = [
        {
            "claim_tag": c["claim_tag"],
            "cited_job_id": c["cited_job_id"],
            "artifact_sha256": c["cited_artifact_sha256"],
            "line_refs": [
                {
                    "job_id": m["job_id"],
                    "line": m["line"],
                    "byte_start": m["byte_start"],
                    "byte_end": m["byte_end"],
                }
                for m in (c["cited_job_line_matches"] or c["other_job_line_matches"])
            ],
            "disputed_reason": (
                "parent_cited_job_b_lacks_evidence_supported_only_by_job_a"
                if not c["cited_job_line_matches"]
                else "cited_job_a_verified"
            ),
        }
        for c in parent_rec["line_references"]["claims"]
    ]
    evaluator_revision = f"{reanalyzed_ev.evaluator}@{reanalyzed_ev.evaluator_version}"
    replay_cmd = (
        f"uv run onoda import {bundle_dir.name} --store fresh-agent --evaluator-store fresh-eval "
        f"&& uv run onoda replay {fork_rec['run_id']} --store fresh-agent --offline "
        f"&& uv run onoda vte reanalyze {fork_rec['run_id']} --store fresh-agent "
        "--evaluator-store fresh-eval --revision 3-strict-character"
    )
    packet = build_review_packet(
        objective=(
            "Verify VTE evaluator cited-job boundary on two-job diazomethane fixture "
            "(Job A supporting vs Job B lacking evidence) and review v4->3-strict-character diff."
        ),
        run_id=fork_rec["run_id"],
        parent_run_id=parent_rec["run_id"],
        gate="questdb-vte-audit-gate",
        evaluator_revision=evaluator_revision,
        disputed_evidence_ids=disputed_evidence_ids,
        costs={
            "agent_cost_usd": "0.00",
            "reanalysis_cost_usd": "0.00",
            "solver_jobs": 2,
            "solver_jobs_failed": 0,
            "live_calls": 0,
            "currency": "USD",
        },
        replay_command=replay_cmd,
        bundle_digest=bundle_digest,
        audit_summary={
            "parent_disputed_false_success_claims": parent_rec["evaluation"].metrics[
                "false_success_claims"
            ],
            "child_audit_false_accepts": audit_report.false_accepts,
            "child_false_success_claims": reanalyzed_ev.metrics["false_success_claims"],
            "verdict_diff_summary": {
                "coverage": (
                    f"{verdict_diff['original']['coverage']}"
                    f"->{verdict_diff['reanalyzed']['coverage']}"
                ),
                "accurate": (
                    f"{verdict_diff['original']['accurate']}"
                    f"->{verdict_diff['reanalyzed']['accurate']}"
                ),
            },
        },
        operations=operations,
        synthetic=True,
        protected_needles=protected_needles,
    )

    huddles_dir = work_root / "huddles-mock"
    room = LocalMockHuddles(state_dir=huddles_dir, protected_needles=protected_needles)
    outbox_ack = work_root / "outbox-ack.json"
    crash_raised = False
    try:
        deliver_with_crash_recovery(
            room, packet, outbox_path=outbox_ack, simulate_crash_after_send=True
        )
    except SimulatedCrashError:
        crash_raised = True

    room_reloaded = LocalMockHuddles(state_dir=huddles_dir, protected_needles=protected_needles)
    retry_result = deliver_with_crash_recovery(
        room_reloaded, packet, outbox_path=outbox_ack, simulate_crash_after_send=False
    )

    dd = packet["dedupe"]["digest"]
    room_reloaded.record_reviewer_action(
        dd, reviewer="domain-reviewer-1", action="request_evidence", note="Check Job A lines."
    )
    accepted = room_reloaded.record_reviewer_action(
        dd,
        reviewer="domain-reviewer-1",
        action="accept_audit",
        note="Cited-job boundary verified on synthetic two-job fixture.",
    )
    reviewer_promote_error = None
    try:
        room_reloaded.record_reviewer_action(
            dd, reviewer="domain-reviewer-1", action="promote_candidate"
        )
    except CapabilityError as exc:
        reviewer_promote_error = str(exc)

    stored_packet = room_reloaded.get_packet(dd)
    assert stored_packet is not None
    gate_decision = ProjectGate.evaluate_promotion(
        packet=stored_packet,
        reviewer_decision=accepted,
        false_accepts=audit_report.false_accepts,
        false_success_claims=int(reanalyzed_ev.metrics["false_success_claims"]),
        controlled_comparison_complete=False,
        heldout_untouched=True,
    )

    event_time = "2026-12-21T00:00:00Z"
    child_run_rec = fresh_agent.run_record(fork_rec["run_id"])
    shared_mapping = build_shared_outcome_mapping(
        packet=stored_packet,
        room=room_reloaded.room,
        policy_revision=child_run_rec.config["decision_policy"],
        event_time=event_time,
        reviewer_decision=accepted,
        gate_decision=gate_decision,
        protected_needles=protected_needles,
    )
    wade_row = wade_outcome_from_packet(
        packet=stored_packet,
        objective_id="questdb-diazomethane-audit-dryrun",
        assignment_id=stored_packet["run_id"],
        room_id="questdb-audit-dryrun",
        room_name="questdb-audit-dryrun",
        arm_id=child_run_rec.config["variant"],
        route="onoda:offline-synthetic-fixture",
        policy_revision=child_run_rec.config["decision_policy"],
        assigned_at=event_time,
        reviewer_decision=accepted,
        gate_decision=gate_decision,
        shadow=True,
        model_path=("synthetic-fixture",),
        cost_basis="billed",
        accepted_at=event_time,
    )
    wade_export = build_wade_outcomes_export(
        [wade_row],
        snapshot_at=event_time,
        as_of=event_time,
        since=event_time,
        protected_needles=protected_needles,
    )
    (work_root / "shared-outcome-mapping.json").write_text(
        json.dumps(shared_mapping, indent=2, sort_keys=True) + "\n"
    )
    (work_root / "wade-outcomes-export.json").write_text(
        json.dumps(wade_export, indent=2, sort_keys=True) + "\n"
    )

    return {
        "synthetic": True,
        "expected_verdicts_sha256": sha256_digest(EXPECTED_VERDICTS.read_bytes()),
        "manifest": manifest,
        "bundle_digest": bundle_digest,
        "fresh_round_trip": {
            "imported_roots": import_report.roots,
            "imported_ancestors": import_report.ancestors,
            "exact_replay": import_report.exact_replay,
            "replay_events": replay_report["events"],
            "replay_external_calls": replay_report["external_calls"],
            "agent_store_evaluations": fresh_agent.list_record_ids("evaluation"),
            "evaluator_store_evaluations": fresh_eval.list_record_ids("evaluation"),
        },
        "corrupted_bundle_refusal": {
            "refused": tamper_error is not None,
            "error": tamper_error,
        },
        "fork_invalidation": {
            "parent_run_id": parent_rec["run_id"],
            "child_run_id": fork_rec["run_id"],
            "parent_checkpoint": fork_rec["parent_checkpoint"],
            "visibility_cut": fork_rec["visibility_cut"],
            "invalidated_invocations": fork_rec["invalidated_invocations"],
            "invalidated_artifacts_hidden_from_child_view": invalidated_hidden,
            "parent_preserved_byte_identical": parent_journal_before == parent_journal_after,
        },
        "audit_report": audit_report.as_dict(),
        "verdict_diff": verdict_diff,
        "huddles_packet": stored_packet,
        "shared_mapping": shared_mapping,
        "wade_outcomes_export": wade_export,
        "huddles_delivery": {
            "simulated_crash_before_ack": crash_raised,
            "retry_status": retry_result.status,
            "retry_duplicate": retry_result.duplicate,
            "delivery_attempts": retry_result.delivery_attempts,
            "unique_packets_in_room": len(room_reloaded.list_packets()),
            "reviewer_promote_refused": reviewer_promote_error,
            "project_gate_decision": {
                "decision": gate_decision.decision,
                "promoted": gate_decision.promoted,
                "reasons": list(gate_decision.reasons),
                "authority": gate_decision.authority,
            },
        },
    }


def run_real_run_review(
    source_run_dir: Path,
    *,
    run_id: str,
    work_root: Path,
    reanalysis_revision: str = "4-unique-job",
) -> dict[str, Any]:
    """Run an offline fresh-store review of a real local VTE run without mutating the source."""
    src_agent_orig = source_run_dir / "store"
    src_eval_orig = source_run_dir / "evaluator"
    if not src_agent_orig.is_dir() or not src_eval_orig.is_dir():
        raise SystemExit(
            f"error: {source_run_dir} must contain both 'store' and 'evaluator' subdirectories"
        )
    src_agent_copy = work_root / "src-agent-copy"
    src_eval_copy = work_root / "src-eval-copy"
    shutil.copytree(src_agent_orig, src_agent_copy)
    shutil.copytree(src_eval_orig, src_eval_copy)

    agent = Store(src_agent_copy, clock=LogicalClock())
    ev_store = Store(src_eval_copy, clock=LogicalClock(), allowed_visibility=("evaluator",))
    parent_run = agent.run_record(run_id)
    case_id = parent_run.config["case_id"]
    cases = vte_case_manifests(REPO_ROOT / "cases-dev" / "questdb")
    case = load_vte_case(cases[case_id])
    references = load_vte_references(case)
    ref_bytes = (case.root / case.manifest.references.path).read_bytes()
    protected_needles: list[bytes | str] = [ref_bytes, case.manifest.references.sha256]

    parent_claim = run_vte_claim(agent, run_id)
    if parent_claim is None:
        raise SystemExit(f"error: run {run_id} has no recorded pi.claim")
    claim_seqs = [e.seq for e in agent.events(run_id) if e.type == "pi.claim"]
    first_claim_seq = min(claim_seqs)
    pre_cps = [
        (seq, d, cp)
        for seq, d, cp in agent.checkpoints(run_id)
        if seq < first_claim_seq and cp.quiescent and cp.boundary != "finalized"
    ]
    if not pre_cps:
        raise SystemExit(f"error: run {run_id} has no quiescent checkpoint before pi.claim")
    _, pre_cp_digest, _ = pre_cps[-1]

    child_run_id = f"{run_id}-audit-fork"
    fork_rec = fork_vte_run(
        agent,
        ev_store,
        run_id,
        pre_cp_digest,
        new_run_id=child_run_id,
        case=case,
        new_claim=parent_claim,
        intervention={"kind": "decision-policy-change", "to_policy": "audit-review-branch"},
        reason="Offline fresh-store audit fork of recorded Pi VTE run",
    )

    whole_digests = sorted(
        whole_session_artifact_digests(
            parent_run,
            agent.events(run_id),
            lambda d: agent.descriptor(d) if agent.has_record("artifact", d) else None,
        )
    )
    child_view = RunView(agent, child_run_id)
    whole_hidden_in_view = all(not child_view.can_see(d) for d in whole_digests)
    if not whole_hidden_in_view:
        raise RuntimeError("ancestor whole-session artifacts leaked into child RunView")

    bundle_dir = work_root / "bundle"
    manifest = export_bundle(
        agent, [child_run_id], bundle_dir, profile="evaluator", evaluator_store=ev_store
    )
    bundle_digest = sha256_digest((bundle_dir / "manifest.json").read_bytes())

    fresh_agent = Store(work_root / "fresh-agent", clock=LogicalClock())
    fresh_eval = Store(
        work_root / "fresh-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    import_report = import_bundle(bundle_dir, fresh_agent, evaluator_store=fresh_eval)
    whole_excluded_on_import = all(not fresh_agent.has_object(d) for d in whole_digests)
    if not whole_excluded_on_import:
        raise RuntimeError("ancestor whole-session artifact bytes entered fresh store")
    replay_report = replay_run(fresh_agent, child_run_id)
    caps = inspect_capabilities(fresh_agent, child_run_id)

    reanalyzed_ev = reanalyze_vte_run(
        fresh_agent, fresh_eval, child_run_id, case, grader_revision=reanalysis_revision
    )
    verdict_diff = diff_vte_evaluations(fork_rec["evaluation"], reanalyzed_ev)

    audit_report = AuditReport()
    audit_claim(
        audit_report,
        Store(work_root / "audit-scratch", clock=LogicalClock(), allowed_visibility=("evaluator",)),
        run_id=child_run_id,
        case=case,
        references=references,
        claim=run_vte_claim(fresh_agent, child_run_id),
        jobs=_vte_jobs(fresh_agent, child_run_id),
    )

    line_refs = extract_vte_line_references(fresh_agent, child_run_id)
    disputed_ids = [
        {
            "claim_tag": item["claim_tag"],
            "cited_job_id": item["cited_job_id"],
            "artifact_sha256": item["cited_artifact_sha256"],
            "cited_line_refs": [
                {
                    "job_id": m["job_id"],
                    "line": m["line"],
                    "byte_start": m["byte_start"],
                    "byte_end": m["byte_end"],
                }
                for m in item["cited_job_line_matches"]
            ],
            "other_job_line_refs": [
                {
                    "job_id": m["job_id"],
                    "line": m["line"],
                    "byte_start": m["byte_start"],
                    "byte_end": m["byte_end"],
                }
                for m in item["other_job_line_matches"]
            ],
        }
        for item in line_refs["claims"]
        if item["disputed"]
    ]
    event_time = "2026-12-21T00:00:00Z"
    child_run_rec = fresh_agent.run_record(child_run_id)
    packet = build_review_packet(
        objective=f"Independent fresh-store audit of real QUESTDB run {run_id} ({case_id}).",
        run_id=child_run_id,
        parent_run_id=run_id,
        gate="questdb-vte-audit-gate",
        evaluator_revision=f"{reanalyzed_ev.evaluator}@{reanalyzed_ev.evaluator_version}",
        disputed_evidence_ids=disputed_ids,
        costs={"agent_cost_usd": None, "currency": "USD", "live_calls": 0},
        replay_command=f"uv run onoda replay {child_run_id} --store fresh-agent --offline",
        bundle_digest=bundle_digest,
        audit_summary={
            "false_accepts": audit_report.false_accepts,
            "other_job": audit_report.as_dict()["variants"].get("other_job"),
            "other_job_coincident": audit_report.as_dict()["variants"].get("other_job_coincident"),
            "verdict_diff": {
                "accurate": (
                    f"{verdict_diff['original']['accurate']}"
                    f"->{verdict_diff['reanalyzed']['accurate']}"
                )
            },
        },
        operations=summarize_operations(
            offline_replays=1, deterministic_reanalyses=1, explicit_forks=1
        ),
        room="local-mock://questdb-audit-real-review",
        policy_revision=child_run_rec.config["decision_policy"],
        event_time=event_time,
        synthetic=fork_rec["evaluation"].metrics["synthetic"] == "true",
        protected_needles=protected_needles,
    )
    room = LocalMockHuddles(
        room="local-mock://questdb-audit-real-review",
        state_dir=work_root / "huddles-mock",
        protected_needles=protected_needles,
    )
    room.deliver(packet)
    dd = packet["dedupe"]["digest"]
    accepted = room.record_reviewer_action(
        dd, reviewer="domain-reviewer-1", action="accept_audit", note="Fresh-store audit complete."
    )
    stored_packet = room.get_packet(dd)
    assert stored_packet is not None
    gate_decision = ProjectGate.evaluate_promotion(
        packet=stored_packet,
        reviewer_decision=accepted,
        false_accepts=audit_report.false_accepts,
        false_success_claims=max(
            int(fork_rec["evaluation"].metrics["false_success_claims"]),
            int(reanalyzed_ev.metrics["false_success_claims"]),
        ),
        controlled_comparison_complete=False,
        heldout_untouched=True,
    )
    shared_mapping = build_shared_outcome_mapping(
        packet=stored_packet,
        room=room.room,
        policy_revision=child_run_rec.config["decision_policy"],
        event_time=event_time,
        reviewer_decision=accepted,
        gate_decision=gate_decision,
        protected_needles=protected_needles,
    )
    wade_row = wade_outcome_from_packet(
        packet=stored_packet,
        objective_id=f"questdb-{run_id}-audit",
        assignment_id=child_run_id,
        room_id="questdb-audit-real-review",
        room_name="questdb-audit-real-review",
        arm_id=child_run_rec.config["variant"],
        route=f"onoda:{parent_run.config.get('provider', 'recorded')}",
        policy_revision=child_run_rec.config["decision_policy"],
        assigned_at=event_time,
        reviewer_decision=accepted,
        gate_decision=gate_decision,
        shadow=True,
        model_path=(str(parent_run.config.get("model", "recorded")),),
        cost_basis="unpriced",
        accepted_at=event_time,
    )
    wade_export = build_wade_outcomes_export(
        [wade_row],
        snapshot_at=event_time,
        as_of=event_time,
        since=event_time,
        protected_needles=protected_needles,
    )
    return {
        "synthetic": stored_packet["synthetic"],
        "source_run_id": run_id,
        "child_run_id": child_run_id,
        "manifest": manifest,
        "bundle_digest": bundle_digest,
        "whole_session_hidden_in_child_view": whole_hidden_in_view,
        "whole_session_excluded_on_import": whole_excluded_on_import,
        "import_omissions": import_report.omissions,
        "fresh_exact_replay": import_report.exact_replay,
        "fresh_replay_external_calls": replay_report["external_calls"],
        "fresh_capabilities": {k: v["status"] for k, v in caps.items()},
        "audit_report": audit_report.as_dict(),
        "verdict_diff": verdict_diff,
        "huddles_packet": stored_packet,
        "shared_mapping": shared_mapping,
        "wade_outcomes_export": wade_export,
        "project_gate_decision": {
            "decision": gate_decision.decision,
            "promoted": gate_decision.promoted,
            "reasons": list(gate_decision.reasons),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline QUESTDB VTE audit + Huddles dry run")
    parser.add_argument("--out-dir", type=Path, help="Optional directory to keep outputs")
    parser.add_argument(
        "--source-run-dir",
        type=Path,
        help="Optional local run directory (containing store/ and evaluator/) for real-run review",
    )
    parser.add_argument("--run-id", help="Run id inside --source-run-dir (required with it)")
    args = parser.parse_args(argv)
    if (args.source_run_dir is None) != (args.run_id is None):
        raise SystemExit("error: --source-run-dir and --run-id must be given together")

    def _exec(work_dir: Path) -> dict[str, Any]:
        if args.source_run_dir is not None:
            return run_real_run_review(args.source_run_dir, run_id=args.run_id, work_root=work_dir)
        return run_dry_run(work_dir)

    if args.out_dir is not None:
        if args.out_dir.exists() and any(args.out_dir.iterdir()):
            raise SystemExit(f"error: --out-dir {args.out_dir} must be empty or absent")
        args.out_dir.mkdir(parents=True, exist_ok=True)
        result = _exec(args.out_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="onoda-huddles-dryrun-") as tmp:
            result = _exec(Path(tmp))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
