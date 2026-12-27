"""Worker-only advisory tests. Edits to the ketene output are synthetic mutations."""

from pathlib import Path

import pytest

from onoda.adapters.pi.claim_review import ClaimAdvice, review_claim
from onoda.adapters.pi.vte import VteJob
from onoda.adapters.pi.vte_contract import ClaimedVte, VteClaim

FIXTURES = Path(__file__).parent / "fixtures" / "orca611-nevpt2"
OUTPUT = (FIXTURES / "ketene_f_target.out").read_bytes()
JOB = VteJob(OUTPUT, True, False)


def state(ev="6.069", job="j0001", irrep="B1", spin=1):
    return ClaimedVte.model_validate(
        dict(job_id=job, spin=spin, irrep=irrep, energy=dict(text=ev, unit="eV"))
    )


def report(*states):
    return VteClaim(case_id="worker", states=states)


def test_absent_report_or_empty_report_has_no_advice():
    assert review_claim(None, {}) == review_claim(report(), {}) == ()


def test_coincident_jobs_and_cache_hits_keep_their_own_evidence():
    claim = report(state("6.0690"), state(job="j0002"), state(job="j0003"), state(job="j0004"))
    jobs = {
        "j0001": JOB,
        "j0002": JOB,
        "j0003": VteJob(OUTPUT, False, True),
        "j0004": VteJob(OUTPUT.replace(b"6.069", b"6.070"), True, False),
    }
    advice = review_claim(claim, jobs)
    assert [a.status for a in advice] == ["match", "match", "match", "mismatch"]
    assert advice[-1] == ClaimAdvice(
        "claim.04", "j0004", "mismatch", "unprinted_energy", ("6.070",)
    )


@pytest.mark.parametrize("energy", ["0.000", "6.070"])
def test_no_implicit_zero_or_scientific_tolerance(energy):
    advice = review_claim(report(state(energy)), {"j0001": JOB})
    assert advice == (ClaimAdvice("claim.01", "j0001", "mismatch", "unprinted_energy", ("6.069",)),)


def test_printed_zero_is_a_match():
    job = VteJob(OUTPUT.replace(b"6.069", b"0.000"), True, False)
    assert review_claim(report(state("0")), {"j0001": job})[0].status == "match"


@pytest.mark.parametrize(
    ("job", "reason"),
    [
        (VteJob(OUTPUT, False, False), "invalid_provenance"),
        (VteJob(OUTPUT, True, True), "invalid_provenance"),
        (VteJob(OUTPUT, True, False, synthetic=True), "synthetic"),
        (VteJob(b"", True, False), "unreliable_log"),
        (VteJob(OUTPUT.split(b"ORCA TERMINATED")[0], True, False), "unreliable_log"),
        (VteJob(OUTPUT.replace(b"6.069", b"bad"), True, False), "unreliable_log"),
        (
            VteJob((FIXTURES / "formaldehyde_nevpt2_np4.out").read_bytes(), True, False),
            "no_comparable_transition",
        ),
    ],
)
def test_inconclusive_evidence_cannot_be_replaced_by_another_job(job, reason):
    claim = report(state("4.102"), state(job="j0002"))
    advice = review_claim(claim, {"j0001": job, "j0003": JOB})
    assert advice == (
        ClaimAdvice("claim.01", "j0001", "inconclusive", reason),
        ClaimAdvice("claim.02", "j0002", "inconclusive", "missing_job"),
    )


def test_spin_irrep_and_method_must_be_comparable():
    claim = report(state(spin=3), state(irrep="A1"), state(irrep=" "), state())
    assert [a.status for a in review_claim(claim, {"j0001": JOB})] == [
        "inconclusive",
        "inconclusive",
        "inconclusive",
        "match",
    ]
    casscf = VteJob(
        OUTPUT.split(b" NEVPT2 TRANSITION ENERGIES")[0] + b"\n****ORCA TERMINATED NORMALLY****\n",
        True,
        False,
    )
    assert review_claim(report(state()), {"j0001": casscf})[0].status == "inconclusive"


@pytest.mark.parametrize("root", [b"ROOT 0, MULT 3", b"ROOT 1, MULT 1"])
def test_wrong_energy_origin_warns_even_when_number_is_printed(root):
    output = OUTPUT.replace(b"ROOT 0, MULT 1", root)
    advice = review_claim(report(state()), {"j0001": VteJob(output, True, False)})
    assert advice == (ClaimAdvice("claim.01", "j0001", "inconclusive", "wrong_reference_root"),)
    assert "ROOT 0, MULT 1" in advice[0].warning


def test_unrelated_root_text_does_not_trigger_warning():
    echo = b"|   1> LOWEST ROOT (ROOT 0, MULT 3, IRREP A1) = 0\n"
    job = VteJob(echo + OUTPUT, True, False)
    advice = review_claim(report(state()), {"j0001": job})
    assert advice[0].status == "match"
    assert advice[0].warning is None
