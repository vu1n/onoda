"""Offline advice on printed transition energies. No references or scientific verdicts."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from onoda.adapters.pi.vte import VteJob
from onoda.adapters.pi.vte_contract import ClaimedVte, VteClaim
from onoda.science.orca_parser import OrcaObservation, parse_orca_output
from onoda.science.vte import normalize_irrep


@dataclass(frozen=True)
class ClaimAdvice:
    claim_id: str
    job_id: str
    status: Literal["match", "mismatch", "inconclusive"]
    reason: str
    printed_ev: tuple[str, ...] = ()

    @property
    def warning(self) -> str | None:
        if self.reason == "wrong_reference_root":
            return (
                f"{self.claim_id} cites {self.job_id}, which has a transition table "
                "with the wrong energy origin. Cite a calculation referenced to "
                "ROOT 0, MULT 1 (singlet ground state), or abstain."
            )
        return None


def review_claim(claim: VteClaim | None, jobs: Mapping[str, VteJob]) -> tuple[ClaimAdvice, ...]:
    """Check each state against its own run's worker receipts. Parse each cited job once.

    No submitted states means no advice. Character, reference identity and accuracy
    are outside the scope of this check.
    """
    if claim is None:
        return ()
    parsed: dict[str, OrcaObservation] = {}

    def review(key: str, state: ClaimedVte) -> ClaimAdvice:
        job_id = state.job_id
        job = jobs.get(job_id)
        if job is None:
            return ClaimAdvice(key, job_id, "inconclusive", "missing_job")
        if job.executed_here == job.cache_hit:
            return ClaimAdvice(key, job_id, "inconclusive", "invalid_provenance")
        if job.synthetic:
            return ClaimAdvice(key, job_id, "inconclusive", "synthetic")
        if job_id not in parsed:
            parsed[job_id] = parse_orca_output(job.output)
        obs = parsed[job_id]
        if obs.termination == "normal" and any(
            p.field == "mr_states"
            and p.state == "unresolved"
            and p.evidence is not None
            and p.evidence.text.lstrip().startswith("LOWEST ROOT (")
            for p in obs.problems
        ):
            return ClaimAdvice(key, job_id, "inconclusive", "wrong_reference_root")
        if obs.termination != "normal" or any(
            p.field in {"mr_states", "casscf_converged"} for p in obs.problems
        ):
            return ClaimAdvice(key, job_id, "inconclusive", "unreliable_log")
        irrep = normalize_irrep(state.irrep)
        if not irrep:
            return ClaimAdvice(key, job_id, "inconclusive", "missing_irrep")
        values = tuple(
            row.energy_ev.value
            for row in obs.mr_states
            if row.method == "SC-NEVPT2"
            and row.multiplicity == state.spin
            and row.symmetry
            and normalize_irrep(row.symmetry) == irrep
            and row.energy_ev
            and row.energy_ev.units == "eV"
        )
        if not values:
            return ClaimAdvice(key, job_id, "inconclusive", "no_comparable_transition")
        if Decimal(state.energy.text) in map(Decimal, values):
            return ClaimAdvice(key, job_id, "match", "printed_transition", values)
        return ClaimAdvice(key, job_id, "mismatch", "unprinted_energy", values)

    return tuple(review(f"claim.{i:02d}", s) for i, s in enumerate(claim.states, 1))
