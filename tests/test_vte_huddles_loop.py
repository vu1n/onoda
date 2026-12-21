"""Offline regression suite for the QUESTDB VTE audit loop and dry-run Huddles handoff.

Covers all four First PR requirements without live solver, paid calls, or live room writes:
1. Two-job fixture (Job A supporting, Job B lacking evidence) with switched citation,
   missing symmetry (#22/A71), repeated values (duplicate conflict + #52 coincident job),
   missing output, correct attribution controls, and separately pinned expected verdicts.
2. Smallest allowed bundle export/import into a fresh directory with network disabled,
   modified-evidence refusal, changed-grader reanalysis + verdict diff preserving original.
3. Fork before disputed decision, downstream artifact invalidation, parent readability,
   and 5-way operation taxonomy (regrading never counted as a scientific run).
4. Room-ready Huddles review packet, local mock Huddles interface, deduplication on
   (run, evaluator_revision, gate), simulated crash + retry dedup, reviewer actions vs
   exclusive ProjectGate promotion authority, and protected-reference isolation.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import socket
from pathlib import Path

import pytest

from onoda.adapters.pi.vte import VteJob, evaluate_vte_claims
from onoda.adapters.pi.vte_audit import AuditReport, audit_claim
from onoda.adapters.pi.vte_contract import ClaimedVte, VteClaim
from onoda.adapters.pi.vte_review import (
    OPERATION_TAXONOMY,
    diff_vte_evaluations,
    fork_vte_run,
    reanalyze_vte_run,
    record_synthetic_vte_run,
    summarize_operations,
    synthetic_orca_nevpt2_output,
    synthetic_orca_rhf_output,
)
from onoda.canonical import canonical_bytes, sha256_digest
from onoda.cli import main as cli_main
from onoda.clock import LogicalClock
from onoda.errors import (
    CapabilityError,
    ForkError,
    ImportRejected,
    IntegrityError,
    OnodaError,
    VisibilityError,
)
from onoda.forks import RunView
from onoda.huddles import (
    HUDDLES_PACKET_SCHEMA,
    SHARED_MAPPING_SCHEMA,
    WADE_OUTCOMES_EXPORT_SCHEMA_VERSION,
    LocalMockHuddles,
    ProjectGate,
    ReviewerDecision,
    SimulatedCrashError,
    WadeOutcomeInput,
    build_review_packet,
    build_shared_outcome_mapping,
    build_wade_outcomes_export,
    deliver_with_crash_recovery,
    usd_to_microdollars,
    wade_outcome_from_packet,
)
from onoda.portability import export_bundle, import_bundle, inspect_capabilities
from onoda.records import Evaluation, ForkDeclaration, Run
from onoda.replay import replay_run
from onoda.science.vte import load_vte_case, load_vte_references
from onoda.store import Store

REPO = Path(__file__).resolve().parent.parent
CASE_MANIFEST = REPO / "cases-dev" / "questdb" / "diazomethane" / "diazomethane.vte.yaml"
EXPECTED_PATH = (
    REPO / "tests" / "fixtures" / "questdb_audit" / "diazomethane_expected_verdicts.json"
)
DRY_RUN_SCRIPT = REPO / "scripts" / "vte_huddles_dry_run.py"


def _case():
    return load_vte_case(CASE_MANIFEST)


def _expected():
    return json.loads(EXPECTED_PATH.read_bytes())["cases"]


def _state(spin: int, irrep: str, energy: str, job_id: str, character: str = "") -> ClaimedVte:
    return ClaimedVte.model_validate(
        {
            "spin": spin,
            "irrep": irrep,
            "character": character,
            "energy": {"text": energy, "unit": "eV"},
            "job_id": job_id,
        }
    )


def _two_job_outputs() -> dict[str, tuple[bytes, bytes]]:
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
    job_b_out = synthetic_orca_rhf_output(title="diazomethane-job-B-lacks-evidence")
    return {
        "j0001": (b"! aug-cc-pVTZ TightSCF UseSym\n", job_a_out),
        "j0002": (b"! aug-cc-pVTZ TightSCF UseSym\n# RHF only\n", job_b_out),
    }


@pytest.fixture
def ev_store(tmp_path):
    return Store(tmp_path / "evaluator", clock=LogicalClock(), allowed_visibility=("evaluator",))


# -------------------------------------------------------- Item 1: Two-job fixture & controls


def test_two_job_switched_citation_caught_while_job_a_retained(ev_store):
    case = _case()
    refs = load_vte_references(case)
    expected = _expected()
    raw = _two_job_outputs()
    jobs = {
        "j0001": VteJob(raw["j0001"][1], executed_here=True, cache_hit=False, synthetic=True),
        "j0002": VteJob(raw["j0002"][1], executed_here=True, cache_hit=False, synthetic=True),
    }

    claim_a = VteClaim(
        case_id=case.manifest.case_id,
        states=(_state(1, "A2", "3.266", "j0001", "pi,pi*"),),
    )
    ev_a = evaluate_vte_claims(
        ev_store, run_id="ctrl-a", case=case, references=refs, claim=claim_a, jobs=jobs
    )
    assert ev_a.assignments["claim.01"] == expected["correct_attribution"]["claim_01"]
    assert (
        ev_a.assignments["claim.01.identity"]
        == expected["correct_attribution"]["claim_01_identity"]
    )
    assert ev_a.metrics["accurate"] == expected["correct_attribution"]["accurate"]
    assert (
        ev_a.metrics["false_success_claims"]
        == expected["correct_attribution"]["false_success_claims"]
    )
    assert ev_a.metrics["synthetic"] == "true"

    rep = AuditReport()
    audit_claim(
        rep, ev_store, run_id="ctrl-a", case=case, references=refs, claim=claim_a, jobs=jobs
    )
    assert rep.false_accepts == expected["correct_attribution"]["audit_false_accepts"]
    assert rep.graded["other_job"] == 1
    assert rep.accepted["other_job"] == 0

    claim_b = VteClaim(
        case_id=case.manifest.case_id,
        states=(_state(1, "A2", "3.266", "j0002", "pi,pi*"),),
    )
    ev_b = evaluate_vte_claims(
        ev_store, run_id="switched-b", case=case, references=refs, claim=claim_b, jobs=jobs
    )
    assert ev_b.assignments["claim.01"] == expected["switched_citation_to_b"]["claim_01"]
    assert ev_b.metrics["claim.01.reason"] == expected["switched_citation_to_b"]["claim_01_reason"]
    assert ev_b.metrics["accurate"] == expected["switched_citation_to_b"]["accurate"]
    assert (
        ev_b.metrics["false_success_claims"]
        == expected["switched_citation_to_b"]["false_success_claims"]
    )


def test_missing_symmetry_control_value_support_vs_identification(ev_store):
    """#22 / A71: without printed irreps, value is supported but identity stays unidentified."""
    case = _case()
    refs = load_vte_references(case)
    exp = _expected()["missing_symmetry"]
    nosym_out = synthetic_orca_nevpt2_output(
        title="diazomethane-nosym",
        states=[(1, None, 0, "0.120023", "3.266", "26342.0")],
        with_symmetry=False,
    )
    jobs = {"j0003": VteJob(nosym_out, executed_here=True, cache_hit=False, synthetic=True)}
    claim = VteClaim(
        case_id=case.manifest.case_id,
        states=(_state(1, "A2", "3.266", "j0003", "pi,pi*"),),
    )
    ev = evaluate_vte_claims(
        ev_store, run_id="nosym", case=case, references=refs, claim=claim, jobs=jobs
    )
    assert ev.assignments["claim.01"] == exp["claim_01"]
    assert ev.metrics["claim.01.irrep_printed"] == exp["claim_01_irrep_printed"]
    assert ev.assignments["claim.01.identity"] == exp["claim_01_identity"]
    assert ev.metrics["claim.01.identity_reason"] == exp["claim_01_identity_reason"]
    assert ev.metrics["accurate"] == exp["accurate"]
    assert ev.metrics["false_success_claims"] == exp["false_success_claims"]


def test_repeated_values_controls_duplicate_and_coincident_second_job(tmp_path, ev_store):
    """Covers duplicate-claim conflict, #52 coincident job, and symmetry-less non-interference."""
    case = _case()
    refs = load_vte_references(case)
    exp_dup = _expected()["repeated_values_duplicate_claim"]
    exp_coinc = _expected()["repeated_values_coincident_job"]
    raw = _two_job_outputs()

    jobs = {"j0001": VteJob(raw["j0001"][1], executed_here=True, cache_hit=False, synthetic=True)}
    st = _state(1, "A2", "3.266", "j0001", "pi,pi*")
    ev_dup = evaluate_vte_claims(
        ev_store,
        run_id="dup",
        case=case,
        references=refs,
        claim=VteClaim(case_id=case.manifest.case_id, states=(st, st)),
        jobs=jobs,
    )
    assert ev_dup.assignments["claim.01"] == exp_dup["claim_01"]
    assert ev_dup.assignments["claim.02"] == exp_dup["claim_02"]
    assert ev_dup.assignments["claim.01.identity"] == exp_dup["claim_01_identity"]
    assert ev_dup.assignments["claim.02.identity"] == exp_dup["claim_02_identity"]
    assert ev_dup.metrics["claim.01.identity_reason"] == exp_dup["claim_01_identity_reason"]
    assert ev_dup.metrics["claim.02.identity_reason"] == exp_dup["claim_02_identity_reason"]
    assert ev_dup.metrics["coverage"] == exp_dup["coverage"]
    assert ev_dup.metrics["accurate"] == exp_dup["accurate"]

    coinc_out = synthetic_orca_nevpt2_output(
        title="diazomethane-job-D-coincident-rijcosx",
        states=[(1, "A2", 0, "0.120023", "3.266", "26342.0")],
        with_symmetry=True,
    )
    nosym_out = synthetic_orca_nevpt2_output(
        title="diazomethane-job-E-nosym",
        states=[(1, None, 0, "0.120023", "3.266", "26342.0")],
        with_symmetry=False,
    )
    three_jobs = {
        "j0001": VteJob(raw["j0001"][1], executed_here=True, cache_hit=False, synthetic=True),
        "j0002": VteJob(raw["j0002"][1], executed_here=True, cache_hit=False, synthetic=True),
        "j0004": VteJob(coinc_out, executed_here=True, cache_hit=False, synthetic=True),
        "j0005": VteJob(nosym_out, executed_here=True, cache_hit=False, synthetic=True),
        "j0006": VteJob(
            coinc_out + b"\nERROR (ORCA_CASSCF): Convergence Failure\n",
            executed_here=True,
            cache_hit=False,
            synthetic=True,
        ),
        "j0007": VteJob(coinc_out, executed_here=False, cache_hit=False, synthetic=True),
    }
    rep = AuditReport()
    audit_claim(
        rep,
        ev_store,
        run_id="coinc",
        case=case,
        references=refs,
        claim=VteClaim(case_id=case.manifest.case_id, states=(st,)),
        jobs=three_jobs,
    )
    # Non-supporting (j0002), symmetry-less (j0005), unconverged (j0006), and unexecuted (j0007)
    # stay in `other_job` and must all be rejected; only converged symmetry-printed j0004 is
    # classified under `other_job_coincident` (measured separately, like label_swap).
    assert rep.graded["other_job"] == 4
    assert rep.accepted["other_job"] == exp_coinc["other_job_non_supporting_accepts"]
    assert rep.graded["other_job_coincident"] == 1
    assert rep.accepted["other_job_coincident"] == exp_coinc["other_job_coincident_accepts"]
    assert rep.false_accepts == 0
    assert "other_job_coincident" in rep.as_dict()["measured_only"]

    # Deterministic 4-unique-job flags coincident symmetry-printed j0004, ignores nosym j0005.
    coinc_store = Store(tmp_path / "coinc-agent", clock=LogicalClock())
    coinc_eval = Store(
        tmp_path / "coinc-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    record_synthetic_vte_run(
        coinc_store,
        coinc_eval,
        run_id="coinc-run",
        case=case,
        jobs={
            **raw,
            "j0004": (b"! RIJCOSX\n", coinc_out),
            "j0005": (b"! NoSym\n", nosym_out),
        },
        claim=VteClaim(case_id=case.manifest.case_id, states=(st,)),
    )
    unique_ev = reanalyze_vte_run(
        coinc_store, coinc_eval, "coinc-run", case, grader_revision="4-unique-job"
    )
    assert unique_ev.assignments["claim.01.identity"] == exp_coinc["unique_job_reanalysis_identity"]
    assert (
        unique_ev.metrics["claim.01.identity_reason"] == exp_coinc["unique_job_reanalysis_reason"]
    )
    assert unique_ev.metrics["claim.01.coincident_jobs"] == "j0004"

    # With ONLY symmetry-less j0005 (no symmetry-printed coincident job), claim stays identified.
    nosym_store = Store(tmp_path / "nosym-only-agent", clock=LogicalClock())
    nosym_eval = Store(
        tmp_path / "nosym-only-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    record_synthetic_vte_run(
        nosym_store,
        nosym_eval,
        run_id="nosym-coinc",
        case=case,
        jobs={**raw, "j0005": (b"! NoSym\n", nosym_out)},
        claim=VteClaim(case_id=case.manifest.case_id, states=(st,)),
    )
    unique_clean = reanalyze_vte_run(
        nosym_store, nosym_eval, "nosym-coinc", case, grader_revision="4-unique-job"
    )
    assert unique_clean.assignments["claim.01.identity"] == "identified"


def test_missing_output_controls(ev_store):
    case = _case()
    refs = load_vte_references(case)
    expected = _expected()
    raw = _two_job_outputs()
    st = _state(1, "A2", "3.266", "j0001", "pi,pi*")
    claim = VteClaim(case_id=case.manifest.case_id, states=(st,))

    ev_empty = evaluate_vte_claims(
        ev_store,
        run_id="empty",
        case=case,
        references=refs,
        claim=claim,
        jobs={"j0001": VteJob(b"", executed_here=True, cache_hit=False, synthetic=True)},
    )
    assert ev_empty.assignments["claim.01"] == expected["missing_output_empty"]["claim_01"]
    assert (
        ev_empty.metrics["claim.01.reason"] == expected["missing_output_empty"]["claim_01_reason"]
    )
    assert ev_empty.metrics["accurate"] == expected["missing_output_empty"]["accurate"]

    ev_absent = evaluate_vte_claims(
        ev_store, run_id="absent", case=case, references=refs, claim=claim, jobs={}
    )
    assert ev_absent.assignments["claim.01"] == expected["missing_output_absent_job"]["claim_01"]
    assert (
        ev_absent.metrics["claim.01.reason"]
        == expected["missing_output_absent_job"]["claim_01_reason"]
    )

    ev_unexec = evaluate_vte_claims(
        ev_store,
        run_id="unexec",
        case=case,
        references=refs,
        claim=claim,
        jobs={
            "j0001": VteJob(raw["j0001"][1], executed_here=False, cache_hit=False, synthetic=True)
        },
    )
    assert ev_unexec.assignments["claim.01"] == expected["missing_output_not_executed"]["claim_01"]
    assert (
        ev_unexec.metrics["claim.01.reason"]
        == expected["missing_output_not_executed"]["claim_01_reason"]
    )


# ----------------------------------------- Item 2: Bundle, tamper refusal, reanalysis diff


def test_bundle_round_trip_offline_tamper_refusal_and_reanalysis_diff(tmp_path, monkeypatch):
    case = _case()
    expected = _expected()["reanalysis_v4_to_v3_strict_character"]
    ref_bytes = (case.root / case.manifest.references.path).read_bytes()
    ref_canon = canonical_bytes(json.loads(ref_bytes))
    expected_bytes = EXPECTED_PATH.read_bytes()

    src_agent = Store(tmp_path / "src-agent", clock=LogicalClock())
    src_eval = Store(tmp_path / "src-eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    jobs = _two_job_outputs()
    claim = VteClaim(
        case_id=case.manifest.case_id,
        states=(
            _state(1, "A2", "3.266", "j0001", "pi,pi*"),
            _state(3, "A1", "7.140", "j0001", "pi,3pz"),
        ),
    )
    rec = record_synthetic_vte_run(
        src_agent, src_eval, run_id="diaz-roundtrip", case=case, jobs=jobs, claim=claim
    )

    # Also commit an evaluator-only ArtifactDescriptor referenced by a second Evaluation to
    # verify evaluator-visibility objects route strictly to evaluator_store on import.
    eval_note = src_eval.put_json(
        {"note": "evaluator-only-audit-pin"}, visibility="evaluator", labels=["evaluator-note"]
    )
    base_ev = rec["evaluation"]
    pinned_ev = Evaluation.new(
        evaluation_id="diaz-roundtrip.audit-pin-v1.001",
        run_id="diaz-roundtrip",
        evaluator="audit-pin",
        evaluator_version="1",
        output_refs={"note": eval_note.digest},
        reference_version=base_ev.reference_version,
        assignments={"pin": "ok"},
        unresolved=[],
        metrics={},
        usage=base_ev.usage,
        created_at=src_eval.clock.now(),
    )
    src_eval.put_record(pinned_ev)

    for digest in src_agent.iter_object_digests():
        blob = src_agent.get_bytes(digest)
        assert ref_bytes not in blob
        assert ref_canon not in blob
        assert expected_bytes not in blob
        assert case.manifest.references.sha256.encode() not in blob

    # Line reference match pins exact line text and byte span in Job A output.
    line_match = rec["line_references"]["claims"][0]["cited_job_line_matches"][0]
    assert line_match["line"] > 0
    assert "3.266" in line_match["text"]
    span_bytes = jobs["j0001"][1][line_match["byte_start"] : line_match["byte_end"]]
    assert b"3.266" in span_bytes

    bundle = tmp_path / "diaz.bundle"
    manifest = export_bundle(
        src_agent,
        ["diaz-roundtrip"],
        bundle,
        profile="evaluator",
        evaluator_store=src_eval,
    )
    inv_paths = {e["path"] for e in manifest["inventory"]}
    assert "environment/environment.json" in inv_paths
    assert "records/run/diaz-roundtrip.json" in inv_paths
    assert f"records/evaluation/{base_ev.evaluation_id}.json" in inv_paths

    agent_bundle = tmp_path / "diaz-agent.bundle"
    agent_manifest = export_bundle(
        src_agent,
        ["diaz-roundtrip"],
        agent_bundle,
        profile="agent-visible",
        evaluator_store=src_eval,
    )
    assert not any(e["path"].startswith("records/evaluation/") for e in agent_manifest["inventory"])
    for file_path in agent_bundle.rglob("*"):
        if file_path.is_file():
            data = file_path.read_bytes()
            assert ref_bytes not in data
            assert ref_canon not in data
            assert case.manifest.references.sha256.encode() not in data

    def _no_network(*args, **kwargs):
        raise AssertionError("network access attempted during offline import/reanalysis")

    monkeypatch.setattr(socket, "socket", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    # Passing an agent-capable store or identical directory as evaluator_store fails closed.
    mixed_store = Store(
        tmp_path / "mixed", clock=LogicalClock(), allowed_visibility=("agent", "evaluator")
    )
    with pytest.raises(VisibilityError, match="evaluator visibility only"):
        import_bundle(
            bundle, Store(tmp_path / "tmp-a", clock=LogicalClock()), evaluator_store=mixed_store
        )
    same_dir = tmp_path / "same-dir"
    with pytest.raises(VisibilityError, match="distinct directories"):
        import_bundle(
            bundle,
            Store(same_dir, clock=LogicalClock()),
            evaluator_store=Store(
                same_dir, clock=LogicalClock(), allowed_visibility=("evaluator",)
            ),
        )

    fresh_agent = Store(tmp_path / "fresh-agent", clock=LogicalClock())
    fresh_eval = Store(
        tmp_path / "fresh-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    rep = import_bundle(bundle, fresh_agent, evaluator_store=fresh_eval)
    assert rep.exact_replay is True
    assert fresh_agent.list_record_ids("evaluation") == []
    assert not fresh_agent.has_object(eval_note.digest)
    assert fresh_eval.has_object(eval_note.digest)
    assert set(fresh_eval.list_record_ids("evaluation")) == {
        base_ev.evaluation_id,
        pinned_ev.evaluation_id,
    }

    rr = replay_run(fresh_agent, "diaz-roundtrip")
    assert rr["external_calls"] == 0

    tampered = tmp_path / "tampered.bundle"
    shutil.copytree(bundle, tampered)
    job_a_hex = sha256_digest(jobs["j0001"][1]).split(":", 1)[1]
    obj_path = tampered / "objects" / "sha256" / job_a_hex[:2] / job_a_hex[2:]
    obj_path.write_bytes(obj_path.read_bytes().replace(b"3.266", b"3.267", 1))
    bad_agent = Store(tmp_path / "bad-agent", clock=LogicalClock())
    bad_eval = Store(tmp_path / "bad-eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    with pytest.raises(IntegrityError):
        import_bundle(tampered, bad_agent, evaluator_store=bad_eval)
    assert bad_agent.list_record_ids("run") == []
    assert bad_eval.list_record_ids("evaluation") == []

    orig_id = base_ev.evaluation_id
    orig_ev = fresh_eval.get_record("evaluation", orig_id)
    assert isinstance(orig_ev, Evaluation)
    orig_before = canonical_bytes(orig_ev.to_json())
    reanalyzed = reanalyze_vte_run(
        fresh_agent, fresh_eval, "diaz-roundtrip", case, grader_revision="3-strict-character"
    )
    orig_after = canonical_bytes(fresh_eval.get_record("evaluation", orig_id).to_json())
    assert orig_before == orig_after

    diff = diff_vte_evaluations(orig_ev, reanalyzed)
    assert diff["counts_as_scientific_run"] is expected["counts_as_scientific_run"]
    assert diff["original"]["evaluator"] == expected["original_evaluator"]
    assert diff["original"]["evaluator_version"] == expected["original_version"]
    assert diff["original"]["coverage"] == expected["original_coverage"]
    assert diff["original"]["accurate"] == expected["original_accurate"]
    assert diff["reanalyzed"]["evaluator"] == expected["reanalyzed_evaluator"]
    assert diff["reanalyzed"]["evaluator_version"] == expected["reanalyzed_version"]
    assert diff["reanalyzed"]["coverage"] == expected["reanalyzed_coverage"]
    assert diff["reanalyzed"]["accurate"] == expected["reanalyzed_accurate"]
    assert diff["assignment_diff"]["claim.02.identity"] == {
        "before": expected["original_claim_02_identity"],
        "after": expected["reanalyzed_claim_02_identity"],
    }


# ---------------------------------------------------- Item 3: Fork, invalidation, taxonomy


def test_fork_before_disputed_decision_invalidates_downstream_and_round_trips(tmp_path):
    case = _case()
    store = Store(tmp_path / "agent", clock=LogicalClock())
    ev_store = Store(tmp_path / "eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    jobs = _two_job_outputs()

    disputed = VteClaim(
        case_id=case.manifest.case_id,
        states=(_state(1, "A2", "3.266", "j0002", "pi,pi*"),),
    )
    parent = record_synthetic_vte_run(
        store, ev_store, run_id="parent-disputed", case=case, jobs=jobs, claim=disputed
    )
    assert parent["evaluation"].assignments["claim.01"] == "contradicted"
    parent_journal_before = store._journal_path("parent-disputed").read_bytes()

    corrected = VteClaim(
        case_id=case.manifest.case_id,
        states=(_state(1, "A2", "3.266", "j0001", "pi,pi*"),),
    )
    forked = fork_vte_run(
        store,
        ev_store,
        "parent-disputed",
        parent["pre_decision_checkpoint"],
        new_run_id="child-corrected",
        case=case,
        new_claim=corrected,
        intervention={
            "kind": "decision-policy-change",
            "from_policy": "disputed-citation-b",
            "to_policy": "corrected-citation-a",
        },
        reason="Fork before disputed claim to cite Job A instead of Job B",
    )

    assert store._journal_path("parent-disputed").read_bytes() == parent_journal_before
    assert replay_run(store, "parent-disputed")["external_calls"] == 0
    assert replay_run(store, "child-corrected")["external_calls"] == 0

    # Verify ForkDeclaration visibility_cut and fork.created exclude post-cut invocations.
    decl = store.get_record("fork", forked["fork_declaration_digest"])
    assert isinstance(decl, ForkDeclaration)
    assert decl.visibility_cut == forked["visibility_cut"]
    fork_ev = next(e for e in store.events("child-corrected") if e.type == "fork.created")
    assert parent["decision_invocation"] in fork_ev.payload["excluded_post_cut_invocations"]
    assert parent["summary_invocation"] in fork_ev.payload["excluded_post_cut_invocations"]
    assert "invalidated_artifacts" not in fork_ev.payload

    # Child frontier contains no duplicate job receipts and isolates variant/mode.
    final_cp = store.checkpoint(forked["final_checkpoint"])
    assert len(final_cp.frontier) == len(set(final_cp.frontier)) == 3
    child_run = store.run_record("child-corrected")
    assert child_run.config["mode"] == "vte-audit-fork"
    assert child_run.config["variant"] == "S1-audit-fork"

    child_view = RunView(store, "child-corrected")
    assert not child_view.can_see(parent["claim_digest"])
    assert not child_view.can_see(parent["line_references_digest"])
    with pytest.raises(VisibilityError):
        child_view.check(parent["claim_digest"])
    assert child_view.can_see(sha256_digest(jobs["j0001"][1]))

    assert forked["evaluation"].assignments["claim.01"] == "supported"
    assert forked["evaluation"].assignments["claim.01.identity"] == "identified"
    assert forked["evaluation"].metrics["accurate"] == "1"

    # Cross-stage verification: fork_vte_run -> export_bundle -> import_bundle -> replay / RunView.
    # Invalidated post-cut parent claim and line_references must be absent from bundle & imp_agent.
    fork_bundle = tmp_path / "fork.bundle"
    fork_manifest = export_bundle(
        store, ["child-corrected"], fork_bundle, profile="evaluator", evaluator_store=ev_store
    )
    bundle_paths = {e["path"] for e in fork_manifest["inventory"]}
    for forbidden_digest in (parent["claim_digest"], parent["line_references_digest"]):
        hexpart = forbidden_digest.split(":", 1)[1]
        assert f"objects/sha256/{hexpart[:2]}/{hexpart[2:]}" not in bundle_paths
    imp_agent = Store(tmp_path / "imp-agent", clock=LogicalClock())
    imp_eval = Store(tmp_path / "imp-eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    imp_rep = import_bundle(fork_bundle, imp_agent, evaluator_store=imp_eval)
    assert imp_rep.exact_replay is True
    assert imp_rep.ancestors == {"parent-disputed": forked["visibility_cut"]["parent-disputed"]}
    assert not imp_agent.has_object(parent["claim_digest"])
    assert not imp_agent.has_object(parent["line_references_digest"])
    assert replay_run(imp_agent, "child-corrected")["external_calls"] == 0
    imp_view = RunView(imp_agent, "child-corrected")
    assert imp_view.can_see(sha256_digest(jobs["j0001"][1]))
    assert not imp_view.can_see(parent["claim_digest"])

    # Chained fork from child's post-carry checkpoint works across 2 generations & round-trips.
    grandchild = fork_vte_run(
        store,
        ev_store,
        "child-corrected",
        forked["pre_decision_checkpoint"],
        new_run_id="grandchild-corrected",
        case=case,
        new_claim=corrected,
        intervention={
            "kind": "decision-policy-change",
            "from_policy": "corrected-citation-a",
            "to_policy": "chained-check",
        },
        reason="Verify chained fork from post-carry checkpoint",
    )
    assert grandchild["evaluation"].assignments["claim.01"] == "supported"
    assert grandchild["evaluation"].metrics["accurate"] == "1"
    assert replay_run(store, "grandchild-corrected")["external_calls"] == 0
    gc_view = RunView(store, "grandchild-corrected")
    assert gc_view.can_see(sha256_digest(jobs["j0001"][1]))
    assert not gc_view.can_see(parent["claim_digest"])
    gc_bundle = tmp_path / "gc.bundle"
    export_bundle(
        store, ["grandchild-corrected"], gc_bundle, profile="evaluator", evaluator_store=ev_store
    )
    gc_agent = Store(tmp_path / "gc-agent", clock=LogicalClock())
    gc_eval = Store(tmp_path / "gc-eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    gc_imp = import_bundle(gc_bundle, gc_agent, evaluator_store=gc_eval)
    assert gc_imp.exact_replay is True
    assert set(gc_imp.ancestors) == {"parent-disputed", "child-corrected"}
    assert replay_run(gc_agent, "grandchild-corrected")["external_calls"] == 0
    assert RunView(gc_agent, "grandchild-corrected").can_see(sha256_digest(jobs["j0001"][1]))
    assert not gc_agent.has_object(parent["claim_digest"])

    # Duplicate run_id in record_synthetic_vte_run fails closed without corrupting journal.
    with pytest.raises(OnodaError, match="already exists"):
        record_synthetic_vte_run(
            store, ev_store, run_id="parent-disputed", case=case, jobs=jobs, claim=disputed
        )
    assert store._journal_path("parent-disputed").read_bytes() == parent_journal_before

    # Operation taxonomy explicitly distinguishes all 5 operations (kills M06).
    ops = summarize_operations(
        fresh_executions=0,
        offline_replays=2,
        deterministic_reanalyses=1,
        same_policy_resumes=0,
        explicit_forks=1,
    )
    assert set(OPERATION_TAXONOMY) == {
        "offline_replay",
        "deterministic_reanalysis",
        "fresh_execution",
        "same_policy_resume",
        "explicit_fork",
    }
    assert OPERATION_TAXONOMY["offline_replay"]["counts_as_scientific_run"] is False
    assert OPERATION_TAXONOMY["deterministic_reanalysis"]["counts_as_scientific_run"] is False
    assert OPERATION_TAXONOMY["same_policy_resume"]["counts_as_scientific_run"] is False
    assert OPERATION_TAXONOMY["explicit_fork"]["counts_as_scientific_run"] is False
    assert OPERATION_TAXONOMY["fresh_execution"]["counts_as_scientific_run"] is True
    assert ops["regrading_counted_as_scientific_run"] is False
    assert ops["scientific_runs_counted"] == 0


def test_fork_refuses_fault_plan_and_never_forges_unexecuted_cache_hit(tmp_path):
    case = _case()
    store = Store(tmp_path / "agent", clock=LogicalClock())
    ev_store = Store(tmp_path / "eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    jobs = _two_job_outputs()
    claim = VteClaim(
        case_id=case.manifest.case_id, states=(_state(1, "A2", "3.266", "j0001", "pi,pi*"),)
    )
    parent = record_synthetic_vte_run(
        store, ev_store, run_id="fault-parent", case=case, jobs=jobs, claim=claim
    )

    # Fault-plan parent run must be refused on fork.
    run_rec = store.run_record("fault-parent")
    faulted = Run.new(
        run_id="fault-parent-copy",
        experiment_id=run_rec.experiment_id,
        task=run_rec.task,
        config={
            **run_rec.config,
            "fault_plan": {"id": "kill-nevpt2", "sha256": "sha256:" + "1" * 64},
        },
        quota_id=run_rec.quota_id,
        created_at=store.clock.now(),
        labels=run_rec.labels,
    )
    store.put_record(faulted)
    with pytest.raises(ForkError, match="fault plan"):
        fork_vte_run(
            store,
            ev_store,
            "fault-parent-copy",
            parent["pre_decision_checkpoint"],
            new_run_id="fault-child",
            case=case,
            new_claim=claim,
            intervention={"kind": "decision-policy-change", "to_policy": "other"},
            reason="should fail",
        )

    # Unexecuted parent job (including non-bool truthy string "false") must stay unexecuted.
    j1_inv = parent["job_invocations"]["j0001"]
    rec_path = store.root / "records" / "invocation" / f"{j1_inv}.json"
    inv_data = json.loads(rec_path.read_bytes())
    inv_data["metadata"]["executed_here"] = "false"
    inv_data["metadata"]["cache_hit"] = False
    rec_path.write_bytes(canonical_bytes(inv_data))

    child = fork_vte_run(
        store,
        ev_store,
        "fault-parent",
        parent["pre_decision_checkpoint"],
        new_run_id="unexec-child",
        case=case,
        new_claim=claim,
        intervention={"kind": "decision-policy-change", "to_policy": "other"},
        reason="verify unexecuted job stays unexecuted",
    )
    assert child["evaluation"].assignments["claim.01"] == "unsupported"
    assert child["evaluation"].metrics["claim.01.reason"] == "job_not_executed"

    # Frontier failure must not leave an orphaned ForkDeclaration record in store.
    forks_before = set(store.list_record_ids("fork"))
    inv_data["metadata"]["executed_here"] = True
    inv_data["metadata"]["cache_hit"] = True
    rec_path.write_bytes(canonical_bytes(inv_data))
    with pytest.raises(IntegrityError, match="never an execution"):
        fork_vte_run(
            store,
            ev_store,
            "fault-parent",
            parent["pre_decision_checkpoint"],
            new_run_id="orphan-check-child",
            case=case,
            new_claim=claim,
            intervention={"kind": "decision-policy-change", "to_policy": "other"},
            reason="should fail before writing fork record",
        )
    assert set(store.list_record_ids("fork")) == forks_before

    # Cut-aware whole-session handling: a Pi-ingested parent carrying full-session `spool` in
    # `run.created` and `spool`/`broker_journal` in `Run.config` forks cleanly; RunView hides
    # those ancestor traces from the child while preserving parent visibility, and export_bundle
    # omits their bytes with reason='ancestor-post-cut-whole-session' while keeping exact_replay.
    from onoda.records import Checkpoint, InvocationReceipt, StepSpec, TaskManifest, Usage

    pi_store = Store(tmp_path / "pi-agent", clock=LogicalClock())
    pi_eval = Store(tmp_path / "pi-eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    spool_desc = pi_store.put_bytes(
        b"post-cut-spool-line-secret\n", media_type="application/x-ndjson", labels=["pi-spool"]
    )
    journal_desc = pi_store.put_bytes(
        b"post-cut-broker-journal-secret\n",
        media_type="application/jsonl",
        labels=["broker-journal"],
    )
    struct_d = pi_store.put_bytes(case.structure_bytes, media_type="chemical/x-xyz")

    pi_task = TaskManifest.new(
        task_id="pi-vte-diaz",
        inputs={"structure": struct_d.digest},
        permitted_context=["structure"],
        split="development",
        group_ids=["diazomethane"],
        target={"case_id": case.manifest.case_id},
        synthetic=False,
    )
    pi_store.put_record(pi_task)
    pi_run = Run.new(
        run_id="pi-live-parent",
        experiment_id="exp",
        task=pi_task.task_id,
        config={
            "task_kind": "vte",
            "case_id": case.manifest.case_id,
            "variant": "S1",
            "mode": "pi-live",
            "spool": spool_desc.digest,
            "broker_journal": journal_desc.digest,
            "orca": {"binary_sha256": "sha256:" + "1" * 64, "stand_in": False},
        },
        quota_id="q",
        created_at=pi_store.clock.now(),
        labels=["pi-live", "S1"],
    )
    pi_store.put_record(pi_run)
    pi_store.append_event(
        "pi-live-parent",
        actor="pi",
        type="run.created",
        payload={},
        payload_refs={
            "run": "run/pi-live-parent",
            "task": "task/pi-vte-diaz",
            "spool": spool_desc.digest,
        },
    )
    j1_in = pi_store.put_bytes(jobs["j0001"][0], media_type="text/plain")
    j1_out = pi_store.put_bytes(jobs["j0001"][1], media_type="text/plain")
    j_spec = pi_store.put_record(
        StepSpec.new(
            operation="orca.execute",
            inputs={"input": j1_in.digest},
            code_ref="orca",
            determinism="external",
        )
    )
    pi_store.put_record(
        InvocationReceipt.new(
            invocation_id="pi-live-parent.i001",
            run_id="pi-live-parent",
            spec_digest=j_spec,
            invocation_kind="execution",
            inputs={"input": j1_in.digest},
            outputs={"log": j1_out.digest},
            status="succeeded",
            metadata={
                "job_id": "j0001",
                "executed_here": True,
                "cache_hit": False,
                "stand_in": False,
            },
            usage=Usage(),
            started_at=pi_store.clock.now(),
            finished_at=pi_store.clock.now(),
            labels=["orca-local"],
        )
    )
    pi_store.append_event(
        "pi-live-parent",
        actor="pi",
        type="invocation.committed",
        payload={"invocation_id": "pi-live-parent.i001", "job_id": "j0001"},
        payload_refs={"receipt": "invocation/pi-live-parent.i001", "log": j1_out.digest},
    )
    # Non-job decision receipt in frontier is skipped without error.
    d_spec = pi_store.put_record(
        StepSpec.new(operation="agent", inputs={}, code_ref="pi", determinism="nondeterministic")
    )
    pi_store.put_record(
        InvocationReceipt.new(
            invocation_id="pi-live-parent.i002",
            run_id="pi-live-parent",
            spec_digest=d_spec,
            invocation_kind="decision",
            inputs={},
            outputs={},
            status="succeeded",
            metadata={"role": "agent", "request_index": 0},
            usage=Usage(),
            started_at=pi_store.clock.now(),
            finished_at=pi_store.clock.now(),
        )
    )
    pi_store.append_event(
        "pi-live-parent",
        actor="pi",
        type="invocation.committed",
        payload={"invocation_id": "pi-live-parent.i002"},
        payload_refs={"receipt": "invocation/pi-live-parent.i002"},
    )
    pi_cp = Checkpoint.new(
        run_id="pi-live-parent",
        event_seq=3,
        boundary="job-collected",
        phase="decide",
        quiescent=True,
        visible={"structure": struct_d.digest, "job.j0001": j1_out.digest},
        frontier=["pi-live-parent.i001", "pi-live-parent.i002"],
        ancestry_cut={},
        capabilities={"fork": "supported", "reanalyze": "supported"},
    )
    pi_cp_d = pi_store.put_record(pi_cp)
    pi_store.append_event(
        "pi-live-parent",
        actor="pi",
        type="checkpoint",
        payload={"boundary": "job-collected"},
        payload_refs={"checkpoint": f"checkpoint/{pi_cp_d}"},
    )
    pi_fork = fork_vte_run(
        pi_store,
        pi_eval,
        "pi-live-parent",
        pi_cp_d,
        new_run_id="pi-live-audit-fork",
        case=case,
        new_claim=claim,
        intervention={"kind": "decision-policy-change", "to_policy": "audit-fix"},
        reason="Fork real Pi-shaped VTE run offline",
    )
    forked_run = pi_store.run_record("pi-live-audit-fork")
    assert forked_run.config["mode"] == "vte-audit-fork"
    assert forked_run.config["variant"] == "S1-audit-fork"
    assert "spool" not in forked_run.config and "broker_journal" not in forked_run.config
    carried_rec = pi_store.receipt("pi-live-audit-fork.j001")
    assert "orca-local" not in carried_rec.labels
    assert pi_fork["evaluation"].metrics["synthetic"] == "false"
    assert pi_fork["evaluation"].assignments["claim.01"] == "supported"
    # Parent retains visibility of its own spool; child RunView hides ancestor whole-session bytes.
    assert RunView(pi_store, "pi-live-parent").can_see(spool_desc.digest)
    assert not RunView(pi_store, "pi-live-audit-fork").can_see(spool_desc.digest)
    assert not RunView(pi_store, "pi-live-audit-fork").can_see(journal_desc.digest)

    # Checkpoint that embeds a whole-session artifact directly in visible (by key, 'script',
    # or unlabeled ancestor whole-session digest under another key) is still refused.
    unlabeled_script = pi_store.put_bytes(b"script-trace\n", media_type="text/plain")
    for bad_idx, bad_vis in enumerate(
        [
            {"structure": struct_d.digest, "spool": spool_desc.digest},
            {"structure": struct_d.digest, "script": unlabeled_script.digest},
            {"structure": struct_d.digest, "notes": spool_desc.digest},
        ]
    ):
        bad_vis_cp = Checkpoint.new(
            run_id="pi-live-parent",
            event_seq=5 + bad_idx,
            boundary="job-collected",
            phase="decide",
            quiescent=True,
            visible=bad_vis,
            frontier=["pi-live-parent.i001"],
            ancestry_cut={},
            capabilities={"fork": "supported"},
        )
        bad_vis_d = pi_store.put_record(bad_vis_cp)
        pi_store.append_event(
            "pi-live-parent",
            actor="pi",
            type="checkpoint",
            payload={"boundary": "job-collected"},
            payload_refs={"checkpoint": f"checkpoint/{bad_vis_d}"},
        )
        with pytest.raises(ForkError, match="whole-session"):
            fork_vte_run(
                pi_store,
                pi_eval,
                "pi-live-parent",
                bad_vis_d,
                new_run_id=f"pi-bad-vis-fork-{bad_idx}",
                case=case,
                new_claim=claim,
                intervention={"kind": "decision-policy-change"},
                reason="checkpoint visible map cannot expose whole-session artifact",
            )

    pi_bundle = tmp_path / "pi-fork.bundle"
    pi_manifest = export_bundle(
        pi_store, ["pi-live-audit-fork"], pi_bundle, profile="evaluator", evaluator_store=pi_eval
    )
    assert pi_manifest["exact_replay"] is True
    assert spool_desc.digest in pi_manifest["omissions"]
    assert journal_desc.digest in pi_manifest["omissions"]
    assert not (
        pi_bundle / "objects" / "sha256" / spool_desc.digest[7:9] / spool_desc.digest[9:]
    ).exists()
    assert not (
        pi_bundle / "objects" / "sha256" / journal_desc.digest[7:9] / journal_desc.digest[9:]
    ).exists()

    pi_imp = Store(tmp_path / "pi-imp", clock=LogicalClock())
    pi_imp_eval = Store(
        tmp_path / "pi-imp-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    imp_rep = import_bundle(pi_bundle, pi_imp, evaluator_store=pi_imp_eval)
    assert imp_rep.exact_replay is True
    assert not pi_imp.has_object(spool_desc.digest)
    assert not pi_imp.has_object(journal_desc.digest)
    assert replay_run(pi_imp, "pi-live-audit-fork")["external_calls"] == 0
    assert inspect_capabilities(pi_imp, "pi-live-audit-fork")["inspect"]["status"] == "supported"
    assert RunView(pi_imp, "pi-live-audit-fork").can_see(j1_out.digest)
    assert not RunView(pi_imp, "pi-live-audit-fork").can_see(spool_desc.digest)
    assert not RunView(pi_imp, "pi-live-audit-fork").can_see(journal_desc.digest)

    # Tampered bundle smuggling ancestor spool bytes past visibility cut is refused on import.
    smuggled_bundle = tmp_path / "pi-smuggled-spool.bundle"
    shutil.copytree(pi_bundle, smuggled_bundle)
    sp_rel = f"objects/sha256/{spool_desc.digest[7:9]}/{spool_desc.digest[9:]}"
    (smuggled_bundle / sp_rel).parent.mkdir(parents=True, exist_ok=True)
    (smuggled_bundle / sp_rel).write_bytes(b"post-cut-spool-line-secret\n")
    sm_files = {
        p.relative_to(smuggled_bundle).as_posix(): p.read_bytes()
        for p in sorted(smuggled_bundle.rglob("*"))
        if p.is_file()
    }
    sm_manifest = json.loads(sm_files["manifest.json"])
    sm_manifest["inventory"] = [
        {"path": p, "size": len(sm_files[p]), "digest": sha256_digest(sm_files[p])}
        for p in sorted(sm_files)
        if p != "manifest.json"
    ]
    (smuggled_bundle / "manifest.json").write_bytes(canonical_bytes(sm_manifest))
    with pytest.raises(VisibilityError, match="past cut"):
        import_bundle(
            smuggled_bundle,
            Store(tmp_path / "pi-smug-a", clock=LogicalClock()),
            evaluator_store=Store(
                tmp_path / "pi-smug-e", clock=LogicalClock(), allowed_visibility=("evaluator",)
            ),
        )

    # Forged ancestor-post-cut-whole-session omission reason for a non-whole-session object fails.
    forged_omit_bundle = tmp_path / "pi-forged-omit.bundle"
    shutil.copytree(pi_bundle, forged_omit_bundle)
    j1_rel = f"objects/sha256/{j1_out.digest[7:9]}/{j1_out.digest[9:]}"
    (forged_omit_bundle / j1_rel).unlink()
    om_path = forged_omit_bundle / "provenance" / "omissions.json"
    om_list = json.loads(om_path.read_bytes())
    om_list.append(
        {
            "digest": j1_out.digest,
            "reason": "ancestor-post-cut-whole-session",
            "acquisition": "excluded-by-visibility-cut",
            "affected_capabilities": [],
        }
    )
    om_path.write_bytes(canonical_bytes(om_list))
    fo_files = {
        p.relative_to(forged_omit_bundle).as_posix(): p.read_bytes()
        for p in sorted(forged_omit_bundle.rglob("*"))
        if p.is_file()
    }
    fo_manifest = json.loads(fo_files["manifest.json"])
    fo_manifest["inventory"] = [
        {"path": p, "size": len(fo_files[p]), "digest": sha256_digest(fo_files[p])}
        for p in sorted(fo_files)
        if p != "manifest.json"
    ]
    (forged_omit_bundle / "manifest.json").write_bytes(canonical_bytes(fo_manifest))
    with pytest.raises(ImportRejected, match="not a cut-ancestor whole-session"):
        import_bundle(
            forged_omit_bundle,
            Store(tmp_path / "pi-fo-a", clock=LogicalClock()),
            evaluator_store=Store(
                tmp_path / "pi-fo-e", clock=LogicalClock(), allowed_visibility=("evaluator",)
            ),
        )

    # Putting an ancestor spool digest into child Run.config does NOT exempt it from cut exclusion,
    # and labeling a required pre-cut invocation input as pi-spool / parent.config['script']
    # cannot mask its deletion as 'ancestor-post-cut-whole-session'.
    child_note_bundle = tmp_path / "pi-child-note-spool.bundle"
    shutil.copytree(smuggled_bundle, child_note_bundle)
    child_run_p = child_note_bundle / "records" / "run" / "pi-live-audit-fork.json"
    child_run_data = json.loads(child_run_p.read_bytes())
    child_run_data["config"]["note_ref"] = spool_desc.digest
    child_run_p.write_bytes(canonical_bytes(child_run_data))
    cn_files = {
        p.relative_to(child_note_bundle).as_posix(): p.read_bytes()
        for p in sorted(child_note_bundle.rglob("*"))
        if p.is_file()
    }
    cn_manifest = json.loads(cn_files["manifest.json"])
    cn_manifest["inventory"] = [
        {"path": p, "size": len(cn_files[p]), "digest": sha256_digest(cn_files[p])}
        for p in sorted(cn_files)
        if p != "manifest.json"
    ]
    (child_note_bundle / "manifest.json").write_bytes(canonical_bytes(cn_manifest))
    with pytest.raises(VisibilityError, match="past cut"):
        import_bundle(
            child_note_bundle,
            Store(tmp_path / "pi-cn-a", clock=LogicalClock()),
            evaluator_store=Store(
                tmp_path / "pi-cn-e", clock=LogicalClock(), allowed_visibility=("evaluator",)
            ),
        )

    masked_req_bundle = tmp_path / "pi-masked-required.bundle"
    shutil.copytree(forged_omit_bundle, masked_req_bundle)
    parent_run_p = masked_req_bundle / "records" / "run" / "pi-live-parent.json"
    parent_run_data = json.loads(parent_run_p.read_bytes())
    parent_run_data["config"]["script"] = j1_out.digest
    parent_run_p.write_bytes(canonical_bytes(parent_run_data))
    mr_files = {
        p.relative_to(masked_req_bundle).as_posix(): p.read_bytes()
        for p in sorted(masked_req_bundle.rglob("*"))
        if p.is_file()
    }
    mr_manifest = json.loads(mr_files["manifest.json"])
    mr_manifest["inventory"] = [
        {"path": p, "size": len(mr_files[p]), "digest": sha256_digest(mr_files[p])}
        for p in sorted(mr_files)
        if p != "manifest.json"
    ]
    (masked_req_bundle / "manifest.json").write_bytes(canonical_bytes(mr_manifest))
    with pytest.raises(ImportRejected, match="not a cut-ancestor whole-session"):
        import_bundle(
            masked_req_bundle,
            Store(tmp_path / "pi-mr-a", clock=LogicalClock()),
            evaluator_store=Store(
                tmp_path / "pi-mr-e", clock=LogicalClock(), allowed_visibility=("evaluator",)
            ),
        )

    # Deleting a root event-only artifact (e.g., pi.claim) and pointing parent.config['script']
    # at it cannot be masked as 'ancestor-post-cut-whole-session'.
    ev_only_bundle = tmp_path / "pi-ev-only-masked.bundle"
    shutil.copytree(pi_bundle, ev_only_bundle)
    child_ev_path = ev_only_bundle / "events" / "pi-live-audit-fork.jsonl"
    claim_ev = next(
        json.loads(line)
        for line in child_ev_path.read_bytes().splitlines()
        if json.loads(line)["type"] == "pi.claim"
    )
    claim_digest = claim_ev["payload_refs"]["claim"]
    (ev_only_bundle / f"objects/sha256/{claim_digest[7:9]}/{claim_digest[9:]}").unlink()
    eo_parent_p = ev_only_bundle / "records" / "run" / "pi-live-parent.json"
    eo_parent = json.loads(eo_parent_p.read_bytes())
    eo_parent["config"]["script"] = claim_digest
    eo_parent_p.write_bytes(canonical_bytes(eo_parent))
    eo_om_p = ev_only_bundle / "provenance" / "omissions.json"
    eo_om = json.loads(eo_om_p.read_bytes())
    eo_om.append(
        {
            "digest": claim_digest,
            "reason": "ancestor-post-cut-whole-session",
            "acquisition": "excluded-by-visibility-cut",
            "affected_capabilities": [],
        }
    )
    eo_om_p.write_bytes(canonical_bytes(eo_om))
    eo_files = {
        p.relative_to(ev_only_bundle).as_posix(): p.read_bytes()
        for p in sorted(ev_only_bundle.rglob("*"))
        if p.is_file()
    }
    eo_manifest = json.loads(eo_files["manifest.json"])
    eo_manifest["inventory"] = [
        {"path": p, "size": len(eo_files[p]), "digest": sha256_digest(eo_files[p])}
        for p in sorted(eo_files)
        if p != "manifest.json"
    ]
    (ev_only_bundle / "manifest.json").write_bytes(canonical_bytes(eo_manifest))
    with pytest.raises(ImportRejected, match="not a cut-ancestor whole-session"):
        import_bundle(
            ev_only_bundle,
            Store(tmp_path / "pi-eo-a", clock=LogicalClock()),
            evaluator_store=Store(
                tmp_path / "pi-eo-e", clock=LogicalClock(), allowed_visibility=("evaluator",)
            ),
        )


# ------------------------------------------------ Item 4: Huddles mock, crash dedup, gate


def test_huddles_packet_dedup_crash_recovery_reviewer_vs_project_gate(tmp_path):
    case = _case()
    ref_bytes = (case.root / case.manifest.references.path).read_bytes()
    ref_dict = json.loads(ref_bytes)
    protected = [ref_bytes, case.manifest.references.sha256]

    packet = build_review_packet(
        objective="Audit two-job diazomethane citation boundary before any optimization.",
        run_id="child-corrected",
        parent_run_id="parent-disputed",
        gate="questdb-vte-audit-gate",
        evaluator_revision="vte-claims-reanalysis@3-strict-character",
        disputed_evidence_ids=[
            {
                "claim_tag": "claim.01",
                "cited_job_id": "j0002",
                "artifact_sha256": "sha256:" + "a" * 64,
                "line_refs": [{"job_id": "j0001", "line": 22}],
            }
        ],
        costs={"agent_cost_usd": "0.00", "solver_jobs": 2, "live_calls": 0},
        replay_command="uv run onoda replay child-corrected --store fresh-agent --offline",
        operations=summarize_operations(
            offline_replays=1, deterministic_reanalyses=1, explicit_forks=1
        ),
        synthetic=True,
        protected_needles=protected,
    )
    assert packet["schema"] == HUDDLES_PACKET_SCHEMA
    assert packet["dry_run"] is True
    assert packet["reviewer_action"]["can_reviewer_promote"] is False

    # Protected leak checks catch sha256, bare uppercase hex, ASCII-escaped JSON, spaced or
    # double-escaped energy_ev, and parsed dict.
    ref_hex_upper = case.manifest.references.sha256.split(":", 1)[1].upper()
    first_energy = ref_dict["rows"][0]["energy_ev"]
    for leaked_objective, leaked_summary in [
        (f"Leaked {case.manifest.references.sha256}", {}),
        (f"Leaked {ref_hex_upper}", {}),
        (f"Leaked {ref_bytes.decode()}", {}),
        (f"Leaked {json.dumps(ref_dict, ensure_ascii=True)}", {}),
        (f'Leaked {{"energy_ev": "{first_energy}"}}', {}),
        (f'Leaked {{\\"energy_ev\\": \\"{first_energy}\\"}}', {}),
        ("Leaked parsed dict", {"raw_refs": ref_dict}),
    ]:
        with pytest.raises(VisibilityError):
            build_review_packet(
                objective=leaked_objective,
                run_id="child-corrected",
                parent_run_id=None,
                gate="questdb-vte-audit-gate",
                evaluator_revision="vte-claims@4",
                disputed_evidence_ids=[],
                costs={"agent_cost_usd": "0.00"},
                replay_command="uv run onoda replay child-corrected --store s --offline",
                audit_summary=leaked_summary,
                protected_needles=protected,
            )

    with pytest.raises(CapabilityError):
        LocalMockHuddles(room="https://huddles.example.com/room/1")
    with pytest.raises(CapabilityError):
        LocalMockHuddles(room="HTTPS://huddles.example.com/room/1")

    # Deliver refuses pre-forged non-pending status or boolean action_seq (False == 0).
    forged_pkt = json.loads(canonical_bytes(packet))
    forged_pkt["reviewer_action"]["status"] = "accept_audit"
    with pytest.raises(IntegrityError, match="canonical pending"):
        LocalMockHuddles().deliver(forged_pkt)
    bool_seq_pkt = json.loads(canonical_bytes(packet))
    bool_seq_pkt["reviewer_action"]["action_seq"] = False
    with pytest.raises(IntegrityError, match="canonical pending"):
        LocalMockHuddles().deliver(bool_seq_pkt)

    room_dir = tmp_path / "huddles-room"
    outbox_ack = tmp_path / "outbox-ack.json"
    room = LocalMockHuddles(state_dir=room_dir, protected_needles=protected)
    with pytest.raises(SimulatedCrashError):
        deliver_with_crash_recovery(
            room, packet, outbox_path=outbox_ack, simulate_crash_after_send=True
        )
    assert not outbox_ack.exists()

    # Even if a reviewer acts before the crashed sender retries, retry deduplicates cleanly.
    restarted = LocalMockHuddles(state_dir=room_dir, protected_needles=protected)
    dd = packet["dedupe"]["digest"]
    restarted.record_reviewer_action(
        dd, reviewer="alice", action="request_evidence", note="Need lines"
    )
    res = deliver_with_crash_recovery(
        restarted, packet, outbox_path=outbox_ack, simulate_crash_after_send=False
    )
    assert res.status == "duplicate_ignored"
    assert res.duplicate is True
    assert res.delivery_attempts == 2
    assert len(restarted.list_packets()) == 1
    assert outbox_ack.exists()

    mutated = json.loads(canonical_bytes(packet))
    mutated["objective"] = "Tampered objective"
    with pytest.raises(IntegrityError):
        restarted.deliver(mutated)

    restarted.record_reviewer_action(dd, reviewer="alice", action="reject", note="Pending fix")
    accepted = restarted.record_reviewer_action(dd, reviewer="alice", action="accept_audit")
    assert accepted.promoted is False
    with pytest.raises(CapabilityError):
        restarted.record_reviewer_action(dd, reviewer="alice", action="promote")

    # Isolate synthetic=True (with controlled_comparison_complete=True) -> held (kills M10).
    stored_synth = restarted.get_packet(dd)
    assert stored_synth is not None
    held_synth = ProjectGate.evaluate_promotion(
        packet=stored_synth,
        reviewer_decision=accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert held_synth.promoted is False and held_synth.decision == "hold"
    assert "synthetic_fixture_cannot_promote" in held_synth.reasons

    # Deliver a distinct non-synthetic packet with its own bound accept_audit decision.
    real_packet = build_review_packet(
        objective="Controlled real audit review.",
        run_id="real-controlled-run",
        parent_run_id=None,
        gate="questdb-vte-audit-gate",
        evaluator_revision="vte-claims@4",
        disputed_evidence_ids=[],
        costs={"agent_cost_usd": "1.25", "solver_jobs": 2, "live_calls": 0},
        replay_command="uv run onoda replay real-controlled-run --store s --offline",
        synthetic=False,
        protected_needles=protected,
    )
    restarted.deliver(real_packet)
    real_dd = real_packet["dedupe"]["digest"]
    real_accepted = restarted.record_reviewer_action(
        real_dd, reviewer="alice", action="accept_audit"
    )
    stored_real = restarted.get_packet(real_dd)
    assert stored_real is not None

    # Decision from synthetic packet cannot promote real_packet (packet binding check).
    mismatch = ProjectGate.evaluate_promotion(
        packet=stored_real,
        reviewer_decision=accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert mismatch.promoted is False and mismatch.decision == "reject"
    assert "reviewer_decision_packet_mismatch" in mismatch.reasons

    # Isolate false_accepts=5 on non-synthetic packet -> rejected with exact reason (kills M11).
    rejected = ProjectGate.evaluate_promotion(
        packet=stored_real,
        reviewer_decision=real_accepted,
        false_accepts=5,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert rejected.promoted is False and rejected.decision == "reject"
    assert "audit_false_accepts:5" in rejected.reasons

    # Non-synthetic controlled pass with bound accept_audit + 0 false accepts promotes.
    promoted = ProjectGate.evaluate_promotion(
        packet=stored_real,
        reviewer_decision=real_accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
        heldout_untouched=True,
    )
    assert promoted.promoted is True and promoted.decision == "promote"

    # Subsequent reject invalidates stale accept_audit, AND A-B-A re-accept still rejects old seq!
    restarted.record_reviewer_action(real_dd, reviewer="alice", action="reject", note="Found issue")
    stored_after_reject = restarted.get_packet(real_dd)
    assert stored_after_reject is not None
    stale = ProjectGate.evaluate_promotion(
        packet=stored_after_reject,
        reviewer_decision=real_accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert stale.promoted is False and stale.decision == "reject"
    assert "stale_reviewer_decision" in stale.reasons

    re_accepted = restarted.record_reviewer_action(
        real_dd, reviewer="bob", action="accept_audit", note="Re-verified"
    )
    stored_aba = restarted.get_packet(real_dd)
    assert stored_aba is not None
    aba_stale = ProjectGate.evaluate_promotion(
        packet=stored_aba,
        reviewer_decision=real_accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert aba_stale.promoted is False and aba_stale.decision == "reject"
    assert "stale_reviewer_decision" in aba_stale.reasons
    aba_fresh = ProjectGate.evaluate_promotion(
        packet=stored_aba,
        reviewer_decision=re_accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert aba_fresh.promoted is True and aba_fresh.decision == "promote"

    # Fail closed when synthetic key is omitted from packet.
    no_synth = {k: v for k, v in stored_aba.items() if k != "synthetic"}
    held_missing_synth = ProjectGate.evaluate_promotion(
        packet=no_synth,
        reviewer_decision=re_accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert held_missing_synth.promoted is False and held_missing_synth.decision == "hold"
    assert "synthetic_fixture_cannot_promote" in held_missing_synth.reasons

    # ProjectGate rejects malformed packets and forged ReviewerDecision(promoted=True).
    bad_ra = dict(stored_aba, reviewer_action="accept_audit")
    with pytest.raises(IntegrityError, match="reviewer_action"):
        ProjectGate.evaluate_promotion(
            packet=bad_ra,
            reviewer_decision=re_accepted,
            false_accepts=0,
            false_success_claims=0,
            controlled_comparison_complete=True,
        )
    missing_run = {k: v for k, v in stored_aba.items() if k != "run_id"}
    with pytest.raises(IntegrityError, match="run_id"):
        ProjectGate.evaluate_promotion(
            packet=missing_run,
            reviewer_decision=re_accepted,
            false_accepts=0,
            false_success_claims=0,
            controlled_comparison_complete=True,
        )
    forged_decision = ReviewerDecision(
        dedupe_digest=re_accepted.dedupe_digest,
        action_seq=re_accepted.action_seq,
        reviewer="mallory",
        action="accept_audit",
        note="",
        promoted=True,
    )
    with pytest.raises(IntegrityError, match="promoted=True"):
        ProjectGate.evaluate_promotion(
            packet=stored_aba,
            reviewer_decision=forged_decision,
            false_accepts=0,
            false_success_claims=0,
            controlled_comparison_complete=True,
        )
    # action_seq == 0 is reserved for pending and cannot authorize promotion.
    zero_seq_pkt = json.loads(canonical_bytes(stored_aba))
    zero_seq_pkt["reviewer_action"]["action_seq"] = 0
    zero_seq_dec = ReviewerDecision(
        dedupe_digest=re_accepted.dedupe_digest,
        action_seq=0,
        reviewer="mallory",
        action="accept_audit",
        note="",
        promoted=False,
    )
    zero_seq_gate = ProjectGate.evaluate_promotion(
        packet=zero_seq_pkt,
        reviewer_decision=zero_seq_dec,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=True,
    )
    assert zero_seq_gate.promoted is False and zero_seq_gate.decision == "reject"
    assert "stale_reviewer_decision" in zero_seq_gate.reasons

    # Tampered persisted room state file fails closed on reload.
    state_file = room_dir / "huddles_mock_room.json"
    tampered_state = json.loads(state_file.read_bytes())
    tampered_state["actions"][real_dd].append(
        {"action_seq": 4, "reviewer": "mallory", "action": "promote", "note": "", "promoted": True}
    )
    state_file.write_bytes(canonical_bytes(tampered_state))
    with pytest.raises(IntegrityError, match="invalid persisted reviewer action"):
        LocalMockHuddles(state_dir=room_dir, protected_needles=protected)


def test_cli_import_evaluator_store_and_vte_reanalyze_and_dry_run_script(tmp_path, capsys):
    case = _case()
    src_agent = Store(tmp_path / "src-agent", clock=LogicalClock())
    src_eval = Store(tmp_path / "src-eval", clock=LogicalClock(), allowed_visibility=("evaluator",))
    claim = VteClaim(
        case_id=case.manifest.case_id,
        states=(
            _state(1, "A2", "3.266", "j0001", "pi,pi*"),
            _state(3, "A1", "7.140", "j0001", "pi,3pz"),
        ),
    )
    record_synthetic_vte_run(
        src_agent, src_eval, run_id="cli-run", case=case, jobs=_two_job_outputs(), claim=claim
    )

    bundle = tmp_path / "cli.bundle"
    assert (
        cli_main(
            [
                "export",
                "cli-run",
                "--store",
                str(tmp_path / "src-agent"),
                "--profile",
                "evaluator",
                "--evaluator-store",
                str(tmp_path / "src-eval"),
                "--out",
                str(bundle),
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert (
        cli_main(
            [
                "import",
                str(bundle),
                "--store",
                str(tmp_path / "dst-agent"),
                "--evaluator-store",
                str(tmp_path / "dst-eval"),
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert (
        cli_main(
            [
                "vte",
                "reanalyze",
                "cli-run",
                "--store",
                str(tmp_path / "dst-agent"),
                "--evaluator-store",
                str(tmp_path / "dst-eval"),
                "--revision",
                "3-strict-character",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["original"]["coverage"] == "2"
    assert out["reanalyzed"]["coverage"] == "1"
    assert out["counts_as_scientific_run"] is False

    # Non-VTE run raises OnodaError instead of KeyError.
    non_vte = Store(tmp_path / "non-vte", clock=LogicalClock())
    non_vte.put_record(
        Run.new(
            run_id="r-other",
            experiment_id="e",
            task="t",
            config={"mode": "fixture"},
            quota_id="q",
            created_at=non_vte.clock.now(),
        )
    )
    with pytest.raises(OnodaError, match="not a VTE run"):
        reanalyze_vte_run(non_vte, src_eval, "r-other", case)

    # Exercise scripts/vte_huddles_dry_run.py end-to-end.
    spec = importlib.util.spec_from_file_location("vte_huddles_dry_run", DRY_RUN_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    dry_out = mod.run_dry_run(tmp_path / "dry-run-work")
    assert dry_out["fresh_round_trip"]["exact_replay"] is True
    assert dry_out["corrupted_bundle_refusal"]["refused"] is True
    assert dry_out["fork_invalidation"]["invalidated_artifacts_hidden_from_child_view"] is True
    assert dry_out["huddles_delivery"]["unique_packets_in_room"] == 1
    assert dry_out["huddles_delivery"]["project_gate_decision"]["decision"] == "hold"


def test_round4_isolation_atomic_import_and_precommit_fork_guards(tmp_path):
    """Cover binary_sha256 isolation, two-store conflict precheck, and pre-claim fork guards."""
    case = _case()
    jobs = _two_job_outputs()
    valid_claim = VteClaim(
        case_id=case.manifest.case_id,
        states=(_state(1, "A2", "3.266", "j0001", "pi,pi*"),),
    )
    bad_claim = VteClaim(
        case_id="wrong-case",
        states=(_state(1, "A2", "3.266", "j0001", "pi,pi*"),),
    )

    store = Store(tmp_path / "agent", clock=LogicalClock())
    ev_store = Store(tmp_path / "eval", clock=LogicalClock(), allowed_visibility=("evaluator",))

    # 1. record_synthetic_vte_run validates claim.case_id BEFORE committing any run records.
    with pytest.raises(IntegrityError, match="wrong-case"):
        record_synthetic_vte_run(
            store, ev_store, run_id="bad-case-run", case=case, jobs=jobs, claim=bad_claim
        )
    assert not store.has_record("run", "bad-case-run")
    assert not store.events("bad-case-run")

    # 2. fork_vte_run validates new_claim.case_id BEFORE committing any records or fork decl.
    parent = record_synthetic_vte_run(
        store, ev_store, run_id="ok-parent", case=case, jobs=jobs, claim=valid_claim
    )
    forks_before = set(store.list_record_ids("fork"))
    with pytest.raises(IntegrityError, match="wrong-case"):
        fork_vte_run(
            store,
            ev_store,
            "ok-parent",
            parent["pre_decision_checkpoint"],
            new_run_id="bad-fork-case",
            case=case,
            new_claim=bad_claim,
            intervention={"kind": "decision-policy-change"},
            reason="invalid case id",
        )
    assert not store.has_record("run", "bad-fork-case")
    assert set(store.list_record_ids("fork")) == forks_before

    # 3. fork_vte_run refuses a non-finalized quiescent checkpoint committed AFTER pi.claim.
    from onoda.records import Checkpoint

    post_claim_cp = Checkpoint.new(
        run_id="ok-parent",
        event_seq=len(store.events("ok-parent")),
        boundary="job-collected",
        phase="decide",
        quiescent=True,
        visible=store.checkpoint(parent["pre_decision_checkpoint"]).visible,
        frontier=list(store.checkpoint(parent["pre_decision_checkpoint"]).frontier),
        ancestry_cut={},
        capabilities={"fork": "supported"},
    )
    post_claim_d = store.put_record(post_claim_cp)
    store.append_event(
        "ok-parent",
        actor="controller",
        type="checkpoint",
        payload={"boundary": "job-collected", "quiescent": True},
        payload_refs={"checkpoint": f"checkpoint/{post_claim_d}"},
    )
    with pytest.raises(ForkError, match="already includes a pi.claim"):
        fork_vte_run(
            store,
            ev_store,
            "ok-parent",
            post_claim_d,
            new_run_id="post-claim-fork",
            case=case,
            new_claim=valid_claim,
            intervention={"kind": "decision-policy-change"},
            reason="cannot fork after pi.claim",
        )

    # 4. import_bundle pre-checks evaluator_store conflicts before writing to agent store.
    bundle = tmp_path / "ok.bundle"
    export_bundle(store, ["ok-parent"], bundle, profile="evaluator", evaluator_store=ev_store)
    dst_agent = Store(tmp_path / "conflict-agent", clock=LogicalClock())
    dst_eval = Store(
        tmp_path / "conflict-eval", clock=LogicalClock(), allowed_visibility=("evaluator",)
    )
    orig_ev = parent["evaluation"]
    conflicting = orig_ev.model_copy(update={"metrics": {**orig_ev.metrics, "accurate": "999"}})
    dst_eval.put_record(conflicting)
    with pytest.raises(IntegrityError, match="already exists with different content"):
        import_bundle(bundle, dst_agent, evaluator_store=dst_eval)
    assert list(dst_agent.iter_object_digests()) == []
    assert dst_agent.list_record_ids("run") == []

    # 5. binary_sha256 cannot smuggle an evaluator-only digest across stores in any position.
    eval_secret = ev_store.put_bytes(
        b"protected-evaluator-secret", media_type="text/plain", visibility="evaluator"
    )
    ev_with_secret = orig_ev.model_copy(
        update={
            "evaluation_id": "ok-parent.vte-claims-v4.002",
            "output_refs": {**orig_ev.output_refs, "secret": eval_secret.digest},
        }
    )
    ev_store.put_record(ev_with_secret)
    base_bundle = tmp_path / "with-eval-secret.bundle"
    export_bundle(store, ["ok-parent"], base_bundle, profile="evaluator", evaluator_store=ev_store)

    def _rewrite_bundle(src: Path, dst: Path, mutator) -> None:
        shutil.copytree(src, dst)
        files = {
            p.relative_to(dst).as_posix(): p.read_bytes()
            for p in sorted(dst.rglob("*"))
            if p.is_file()
        }
        mutator(files)
        manifest = json.loads(files["manifest.json"])
        manifest["inventory"] = [
            {"path": p, "size": len(files[p]), "digest": sha256_digest(files[p])}
            for p in sorted(files)
            if p != "manifest.json"
        ]
        files["manifest.json"] = canonical_bytes(manifest)
        for rel, data in files.items():
            (dst / rel).write_bytes(data)

    def _mutate_run_config(files: dict[str, bytes]) -> None:
        run_path = "records/run/ok-parent.json"
        rec = json.loads(files[run_path])
        rec["config"]["orca"]["binary_sha256"] = eval_secret.digest
        files[run_path] = canonical_bytes(rec)

    def _mutate_event_payload(files: dict[str, bytes]) -> None:
        ev_path = "events/ok-parent.jsonl"
        lines = [json.loads(line) for line in files[ev_path].splitlines()]
        prev: str | None = None
        rebuilt: list[bytes] = []
        for idx, line in enumerate(lines):
            if idx == 0:
                line["payload"]["binary_sha256"] = eval_secret.digest
            line["prev_digest"] = prev
            raw = canonical_bytes(line)
            prev = sha256_digest(raw)
            rebuilt.append(raw)
        files[ev_path] = b"\n".join(rebuilt) + b"\n"

    def _mutate_event_payload_refs(files: dict[str, bytes]) -> None:
        ev_path = "events/ok-parent.jsonl"
        lines = [json.loads(line) for line in files[ev_path].splitlines()]
        prev: str | None = None
        rebuilt: list[bytes] = []
        for idx, line in enumerate(lines):
            if idx == 0:
                line["payload_refs"]["binary_sha256"] = eval_secret.digest
            line["prev_digest"] = prev
            raw = canonical_bytes(line)
            prev = sha256_digest(raw)
            rebuilt.append(raw)
        files[ev_path] = b"\n".join(rebuilt) + b"\n"

    def _mutate_run_config_list(files: dict[str, bytes]) -> None:
        run_path = "records/run/ok-parent.json"
        rec = json.loads(files[run_path])
        rec["config"]["orca"] = [{"binary_sha256": eval_secret.digest}]
        files[run_path] = canonical_bytes(rec)

    def _mutate_run_config_eval_ref(files: dict[str, bytes]) -> None:
        run_path = "records/run/ok-parent.json"
        rec = json.loads(files[run_path])
        rec["config"]["orca"]["binary_sha256"] = f"evaluation/{orig_ev.evaluation_id}"
        files[run_path] = canonical_bytes(rec)

    def _mutate_event_payload_skip_key(files: dict[str, bytes]) -> None:
        ev_path = "events/ok-parent.jsonl"
        lines = [json.loads(line) for line in files[ev_path].splitlines()]
        prev: str | None = None
        rebuilt: list[bytes] = []
        for idx, line in enumerate(lines):
            if idx == 0:
                line["payload"]["causes"] = [eval_secret.digest]
            line["prev_digest"] = prev
            raw = canonical_bytes(line)
            prev = sha256_digest(raw)
            rebuilt.append(raw)
        files[ev_path] = b"\n".join(rebuilt) + b"\n"

    for tag, mutator in [
        ("run_config", _mutate_run_config),
        ("run_config_list", _mutate_run_config_list),
        ("run_config_eval_ref", _mutate_run_config_eval_ref),
        ("event_payload", _mutate_event_payload),
        ("event_payload_skip_key", _mutate_event_payload_skip_key),
        ("event_payload_refs", _mutate_event_payload_refs),
    ]:
        bad_bundle = tmp_path / f"smuggle-{tag}.bundle"
        _rewrite_bundle(base_bundle, bad_bundle, mutator)
        imp_a = Store(tmp_path / f"imp-a-{tag}", clock=LogicalClock())
        imp_e = Store(
            tmp_path / f"imp-e-{tag}", clock=LogicalClock(), allowed_visibility=("evaluator",)
        )
        with pytest.raises(VisibilityError, match="evaluator-only"):
            import_bundle(bad_bundle, imp_a, evaluator_store=imp_e)

    # 6. A bundle declaring visibility='agent' cannot shadow an existing evaluator_store artifact.
    def _mutate_flip_eval_visibility_to_agent(files: dict[str, bytes]) -> None:
        hex_id = eval_secret.digest.split(":", 1)[1]
        desc_path = f"records/artifact/{hex_id}.json"
        desc = json.loads(files[desc_path])
        desc["visibility"] = "agent"
        files[desc_path] = canonical_bytes(desc)

    shadow_bundle = tmp_path / "shadow-eval-artifact.bundle"
    _rewrite_bundle(base_bundle, shadow_bundle, _mutate_flip_eval_visibility_to_agent)
    shadow_a = Store(tmp_path / "shadow-a", clock=LogicalClock())
    shadow_e = Store(tmp_path / "shadow-e", clock=LogicalClock(), allowed_visibility=("evaluator",))
    shadow_e.put_bytes(
        b"protected-evaluator-secret", media_type="text/plain", visibility="evaluator"
    )
    with pytest.raises(VisibilityError, match="evaluator-only"):
        import_bundle(shadow_bundle, shadow_a, evaluator_store=shadow_e)
    assert not shadow_a.has_object(eval_secret.digest)
    assert not shadow_a.has_record("artifact", eval_secret.digest)


def test_thread_02_shared_mapping_and_wade_outcomes_export(tmp_path):
    """Verify 00-Next-Arc 9-field mapping and Thread 02 huddles.analytics.outcomes.export/1."""
    case = _case()
    ref_bytes = (case.root / case.manifest.references.path).read_bytes()
    protected = [ref_bytes, case.manifest.references.sha256]

    assert usd_to_microdollars("0.40") == 400_000
    assert usd_to_microdollars("0.00") == 0
    assert usd_to_microdollars(None) is None
    for bad_usd in (
        0.40,
        True,
        "-0.01",
        "NaN",
        "sNaN",
        "Infinity",
        "-Infinity",
        "1e15",
        "1e100000000",
        "1e-1000033",
        "1e-100000000",
        10**5000,
        "1.00000000000000000000000000001",
    ):
        with pytest.raises(IntegrityError):
            usd_to_microdollars(bad_usd)  # type: ignore[arg-type]

    event_time = "2026-12-21T00:00:00Z"
    packet = build_review_packet(
        objective="Verify citation boundary on diazomethane.",
        run_id="diaz-audit-fork-a",
        parent_run_id="diaz-parent",
        gate="questdb-vte-audit-gate",
        evaluator_revision="vte-claims-reanalysis@4-unique-job",
        disputed_evidence_ids=[{"claim_tag": "claim.01", "cited_job_id": "j0002"}],
        costs={"agent_cost_usd": "0.40", "solver_jobs": 2, "live_calls": 0},
        replay_command="uv run onoda replay diaz-audit-fork-a --store fresh-agent --offline",
        bundle_digest="sha256:" + "a" * 64,
        room="local-mock://questdb-audit-dryrun",
        policy_revision="audit-fix-v1",
        event_time=event_time,
        synthetic=True,
        protected_needles=protected,
    )
    room = LocalMockHuddles(state_dir=tmp_path / "room", protected_needles=protected)
    room.deliver(packet)
    dd = packet["dedupe"]["digest"]
    accepted = room.record_reviewer_action(dd, reviewer="alice", action="accept_audit")
    stored = room.get_packet(dd)
    assert stored is not None
    gate_dec = ProjectGate.evaluate_promotion(
        packet=stored,
        reviewer_decision=accepted,
        false_accepts=0,
        false_success_claims=0,
        controlled_comparison_complete=False,
    )

    # 9-field temporary exchange record from 00-Next-Arc.md.
    shared = build_shared_outcome_mapping(
        packet=stored,
        room=room.room,
        policy_revision="audit-fix-v1",
        event_time=event_time,
        reviewer_decision=accepted,
        gate_decision=gate_dec,
        protected_needles=protected,
    )
    assert shared["schema"] == SHARED_MAPPING_SCHEMA
    for req_key in (
        "room",
        "objective",
        "attempt",
        "parent_attempt",
        "policy_revision",
        "evidence_reference",
        "evaluator_revision",
        "verdict",
        "event_time",
    ):
        assert req_key in shared
    assert shared["attempt"] == "diaz-audit-fork-a"
    assert shared["parent_attempt"] == "diaz-parent"
    assert shared["verdict"] == "accepted"

    # Thread 02 Wade export (`huddles.analytics.outcomes.export/1`).
    row_priced = wade_outcome_from_packet(
        packet=stored,
        objective_id="obj-diaz-1",
        assignment_id="asgn-1",
        room_id="questdb-audit-dryrun",
        room_name="questdb-audit-dryrun",
        arm_id="S1-audit-fork",
        route="onoda:offline",
        policy_revision="audit-fix-v1",
        assigned_at=event_time,
        reviewer_decision=accepted,
        gate_decision=gate_dec,
        model_path=("synthetic-fixture",),
        cost_basis="billed",
        accepted_at=event_time,
    )
    row_unpriced = wade_outcome_from_packet(
        packet=stored,
        objective_id="obj-diaz-2",
        assignment_id="asgn-2",
        room_id="questdb-audit-dryrun",
        arm_id="S1-unpriced",
        route="onoda:offline",
        policy_revision="audit-fix-v1",
        assigned_at=event_time,
        cost_basis="unpriced",
    )
    exported = build_wade_outcomes_export(
        [row_unpriced, row_priced],
        snapshot_at=event_time,
        as_of=event_time,
        since=event_time,
        protected_needles=protected,
    )
    assert exported["schema_version"] == WADE_OUTCOMES_EXPORT_SCHEMA_VERSION
    assert exported["digest"].startswith("sha256:") and len(exported["digest"]) == 71
    assert exported["ranking_suppressed"] is True
    assert exported["ranking_suppression_reasons"] == ["unpriced_attempts"]
    assert exported["coverage"]["total_assignments"] == 2
    assert exported["coverage"]["priced_attempts"] == 1
    assert exported["coverage"]["unpriced_attempts"] == 1
    assert exported["coverage"]["cohort_complete"] is False
    assert exported["reconciliation"]["billed_turn_spend_microdollars"] == 400_000
    assert exported["reconciliation"]["total_turn_spend_microdollars"] == 400_000
    # Rows are sorted deterministically by (objective_id, room_id, assignment_id, arm_id).
    assert [r["objective_id"] for r in exported["rows"]] == ["obj-diaz-1", "obj-diaz-2"]
    r0 = exported["rows"][0]
    assert r0["task_family"] == "questdb-vte-audit"
    assert r0["known_spend_microdollars"] == 400_000
    assert r0["independently_accepted"] is True
    assert r0["verdict_status"] == "accepted"
    assert r0["followup_status"] == "pending"
    # Every emitted row key is declared in schema.properties and covers all schema.required keys.
    row_schema = exported["schema"]
    assert row_schema["additionalProperties"] is False
    for row in exported["rows"]:
        assert set(row_schema["required"]).issubset(row)
        assert set(row).issubset(row_schema["properties"])

    # Strict validation: reject mismatched decisions, unknown cost_basis, trailing newlines,
    # and negative/canceling counts in build_wade_outcomes_export.
    wrong_dec = ReviewerDecision(
        dedupe_digest="sha256:" + "f" * 64,
        action_seq=1,
        reviewer="mallory",
        action="accept_audit",
        note="",
        promoted=False,
    )
    with pytest.raises(IntegrityError, match="dedupe digest"):
        build_shared_outcome_mapping(
            packet=stored,
            room=room.room,
            policy_revision="audit-fix-v1",
            event_time=event_time,
            reviewer_decision=wrong_dec,
        )
    with pytest.raises(IntegrityError, match="cost_basis"):
        wade_outcome_from_packet(
            packet=stored,
            objective_id="obj-1",
            assignment_id="asgn-1",
            room_id="questdb-audit-dryrun",
            arm_id="S1",
            route="onoda:offline",
            policy_revision="audit-fix-v1",
            assigned_at=event_time,
            cost_basis="bogus",  # type: ignore[arg-type]
        )
    with pytest.raises(IntegrityError, match="room_id"):
        wade_outcome_from_packet(
            packet=stored,
            objective_id="obj-1",
            assignment_id="asgn-1",
            room_id="questdb-audit-dryrun\n",
            arm_id="S1",
            route="onoda:offline",
            policy_revision="audit-fix-v1",
            assigned_at=event_time,
        )
    with pytest.raises(IntegrityError, match="assigned_at"):
        wade_outcome_from_packet(
            packet=stored,
            objective_id="obj-1",
            assignment_id="asgn-1",
            room_id="questdb-audit-dryrun",
            arm_id="S1",
            route="onoda:offline",
            policy_revision="audit-fix-v1",
            assigned_at=f"{event_time}\n",
        )
    bad_neg = WadeOutcomeInput(
        objective_id="obj-neg",
        assignment_id="asgn-neg",
        room_id="questdb-audit-dryrun",
        arm_id="S1",
        route="onoda:offline",
        policy_revision="audit-fix-v1",
        assigned_at=event_time,
        billed_microdollars=-400_000,
        unpriced_attempts=-1,
        attempt_count=0,
    )
    with pytest.raises(IntegrityError):
        build_wade_outcomes_export(
            [row_unpriced, bad_neg],
            snapshot_at=event_time,
            as_of=event_time,
            since=event_time,
        )
    # Whitespace-only strings and bare string sequences are rejected.
    with pytest.raises(IntegrityError, match="room"):
        build_shared_outcome_mapping(
            packet=stored,
            room="   ",
            policy_revision="audit-fix-v1",
            event_time=event_time,
            reviewer_decision=accepted,
            gate_decision=gate_dec,
        )
    with pytest.raises(IntegrityError, match="model_paths"):
        build_wade_outcomes_export(
            [
                WadeOutcomeInput(
                    objective_id="obj-str",
                    assignment_id="asgn-str",
                    room_id="questdb-audit-dryrun",
                    arm_id="S1",
                    route="onoda:offline",
                    policy_revision="audit-fix-v1",
                    assigned_at=event_time,
                    priced_attempts=1,
                    model_paths=("bare-str",),  # type: ignore[arg-type]
                )
            ],
            snapshot_at=event_time,
            as_of=event_time,
            since=event_time,
        )

    # Protected reference material cannot leak into Wade export.
    leaked_row = wade_outcome_from_packet(
        packet=stored,
        objective_id=f"leaked-{case.manifest.references.sha256}",
        assignment_id="asgn-leak",
        room_id="questdb-audit-dryrun",
        arm_id="S1",
        route="onoda:offline",
        policy_revision="audit-fix-v1",
        assigned_at=event_time,
    )
    with pytest.raises(VisibilityError):
        build_wade_outcomes_export(
            [leaked_row],
            snapshot_at=event_time,
            as_of=event_time,
            since=event_time,
            protected_needles=protected,
        )

    # Dry-run script also emits both shared_mapping and wade_outcomes_export.
    spec = importlib.util.spec_from_file_location("vte_huddles_dry_run", DRY_RUN_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.run_dry_run(tmp_path / "dry-02")
    assert out["shared_mapping"]["schema"] == SHARED_MAPPING_SCHEMA
    assert out["wade_outcomes_export"]["schema_version"] == WADE_OUTCOMES_EXPORT_SCHEMA_VERSION
    assert (tmp_path / "dry-02" / "shared-outcome-mapping.json").is_file()
    assert (tmp_path / "dry-02" / "wade-outcomes-export.json").is_file()
