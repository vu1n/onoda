"""Dry-run Huddles review packet builder, local mock interface, and project-gate boundary.

Offline and local-only:
- Produces canonical, float-free `onoda.huddles-review-packet/1` packets for
  human review of QUESTDB VTE audit cases.
- `LocalMockHuddles` mocks the Huddles room delivery/action interface locally
  with zero network access and zero live room writes.
- Delivered packets are stored immutably and deduplicated on
  `(run_id, evaluator_revision, gate)` so crash-recovery retries return
  `duplicate_ignored` even after a reviewer has recorded an action; conflicting
  delivery payloads fail closed.
- Reviewer actions (`request_evidence`, `reject`, `accept_audit`) append to the
  action log and project the latest status on read (subsequent actions supersede
  earlier ones; reviewers never promote; only `ProjectGate` may promote).
- Protected reference material is refused if it ever appears in a packet in raw,
  JSON-escaped, or canonicalized JSON form.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from onoda.canonical import canonical_bytes, digest_of
from onoda.errors import CapabilityError, IntegrityError, OnodaError, VisibilityError

HUDDLES_PACKET_SCHEMA = "onoda.huddles-review-packet/1"
ReviewerAction = Literal["request_evidence", "reject", "accept_audit"]
_REVIEWER_ACTIONS: dict[str, ReviewerAction] = {
    "request_evidence": "request_evidence",
    "reject": "reject",
    "accept_audit": "accept_audit",
}
REVIEWER_ACTIONS: tuple[ReviewerAction, ...] = tuple(_REVIEWER_ACTIONS.values())


class SimulatedCrashError(OnodaError):
    """Raised in crash-recovery dry runs after room persistence and before caller ack."""


def packet_dedupe(run_id: str, evaluator_revision: str, gate: str) -> dict[str, str]:
    """Deterministic deduplication identity on `(run_id, evaluator_revision, gate)`."""
    if not (run_id.strip() and evaluator_revision.strip() and gate.strip()):
        raise IntegrityError("run_id, evaluator_revision, and gate must be non-empty")
    key = f"{run_id}|{evaluator_revision}|{gate}"
    digest = digest_of({"run_id": run_id, "evaluator_revision": evaluator_revision, "gate": gate})
    return {
        "run_id": run_id,
        "evaluator_revision": evaluator_revision,
        "gate": gate,
        "key": key,
        "digest": digest,
    }


def _needle_variants(needle: bytes | str) -> list[bytes]:
    """Raw, JSON-escaped string, and canonicalized-JSON variants of a protected needle."""
    raw = needle.encode("utf-8") if isinstance(needle, str) else needle
    if not raw:
        return []
    variants = [raw]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return variants
    escaped = json.dumps(text, ensure_ascii=False).encode("utf-8")[1:-1]
    if escaped and escaped not in variants:
        variants.append(escaped)
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, (dict, list)):
        try:
            canon = canonical_bytes(parsed)
        except Exception:
            canon = None
        if canon and canon not in variants:
            variants.append(canon)
        # Also catch individual reference rows/labels if a VteReferences JSON blob is supplied.
        if isinstance(parsed, dict) and isinstance(parsed.get("rows"), list):
            for row in parsed["rows"]:
                if isinstance(row, dict):
                    label = row.get("label")
                    if isinstance(label, str) and len(label) >= 4:
                        lb = label.encode("utf-8")
                        if lb not in variants:
                            variants.append(lb)
    return variants


# review packets never carry protected references or credentials (evaluator-isolation)
def check_packet_leaks(
    packet: dict[str, Any], *, protected_needles: Iterable[bytes | str] = ()
) -> None:
    """Fail closed if any protected reference bytes or secret strings appear in `packet`."""
    raw = canonical_bytes(packet)
    for needle in protected_needles:
        for variant in _needle_variants(needle):
            if variant in raw:
                raise VisibilityError(
                    "protected reference or secret material leaked into Huddles packet"
                )


def build_review_packet(
    *,
    objective: str,
    run_id: str,
    parent_run_id: str | None,
    gate: str,
    evaluator_revision: str,
    disputed_evidence_ids: list[dict[str, Any]],
    costs: dict[str, Any],
    replay_command: str,
    bundle_digest: str | None = None,
    audit_summary: dict[str, Any] | None = None,
    operations: dict[str, Any] | None = None,
    synthetic: bool = False,
    protected_needles: Iterable[bytes | str] = (),
) -> dict[str, Any]:
    """Construct a room-ready, float-free Huddles review packet."""
    dedupe = packet_dedupe(run_id, evaluator_revision, gate)
    packet: dict[str, Any] = {
        "schema": HUDDLES_PACKET_SCHEMA,
        "dry_run": True,
        "synthetic": synthetic,
        "dedupe": dedupe,
        "objective": objective,
        "run_id": run_id,
        "parent_run_id": parent_run_id,
        "gate": gate,
        "evaluator_revision": evaluator_revision,
        "disputed_evidence_ids": disputed_evidence_ids,
        "reviewer_action": {
            "status": "pending",
            "allowed_actions": list(REVIEWER_ACTIONS),
            "promotion_authority": "project-gate-only",
            "can_reviewer_promote": False,
        },
        "costs": costs,
        "replay_command": replay_command,
        "bundle_digest": bundle_digest,
        "audit_summary": audit_summary or {},
        "operations": operations or {},
    }
    check_packet_leaks(packet, protected_needles=protected_needles)
    return packet


@dataclass(frozen=True)
class DeliveryResult:
    status: Literal["delivered", "duplicate_ignored"]
    dedupe_key: str
    dedupe_digest: str
    delivery_attempts: int
    duplicate: bool
    room: str


@dataclass(frozen=True)
class ReviewerDecision:
    dedupe_digest: str
    reviewer: str
    action: ReviewerAction
    note: str
    promoted: bool = False


@dataclass(frozen=True)
class GateDecision:
    gate: str
    run_id: str
    evaluator_revision: str
    decision: Literal["promote", "hold", "reject"]
    promoted: bool
    reasons: tuple[str, ...]
    authority: str = "project-gate"


class HuddlesClient(Protocol):
    """Minimal Huddles room delivery and review-action interface."""

    def deliver(self, packet: dict[str, Any]) -> DeliveryResult: ...
    def record_reviewer_action(
        self, dedupe_digest: str, *, reviewer: str, action: str, note: str = ""
    ) -> ReviewerDecision: ...
    def get_packet(self, dedupe_digest: str) -> dict[str, Any] | None: ...
    def list_packets(self) -> list[dict[str, Any]]: ...


class LocalMockHuddles:
    """Offline local mock of the Huddles interface. Never touches network or live rooms.

    Stores delivered packets immutably keyed on `(run_id, evaluator_revision, gate)`
    and tracks reviewer actions separately, projecting the latest action status on
    read so crash-recovery retries always deduplicate cleanly.
    """

    def __init__(
        self,
        *,
        room: str = "local-mock://questdb-audit-dryrun",
        state_dir: Path | None = None,
        protected_needles: Iterable[bytes | str] = (),
    ) -> None:
        if room.startswith(("http://", "https://", "wss://", "ws://")):
            raise CapabilityError("LocalMockHuddles refuses live or remote room endpoints")
        self.room = room
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self._protected = tuple(protected_needles)
        self._packets: dict[str, dict[str, Any]] = {}
        self._attempts: dict[str, int] = {}
        self._actions: dict[str, list[dict[str, Any]]] = {}
        if self.state_dir is not None:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self._load()

    def _state_file(self) -> Path | None:
        return (self.state_dir / "huddles_mock_room.json") if self.state_dir is not None else None

    def _load(self) -> None:
        path = self._state_file()
        if path is None or not path.exists():
            return
        data = json.loads(path.read_bytes())
        self._packets = dict(data.get("packets", {}))
        self._attempts = dict(data.get("attempts", {}))
        self._actions = dict(data.get("actions", {}))

    def _save(self) -> None:
        path = self._state_file()
        if path is None:
            return
        payload = canonical_bytes(
            {
                "room": self.room,
                "packets": self._packets,
                "attempts": self._attempts,
                "actions": self._actions,
            }
        )
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def _projected(self, dedupe_digest: str) -> dict[str, Any]:
        pkt = json.loads(canonical_bytes(self._packets[dedupe_digest]))
        actions = self._actions.get(dedupe_digest) or []
        if actions:
            pkt["reviewer_action"]["status"] = actions[-1]["action"]
        return pkt

    def deliver(self, packet: dict[str, Any]) -> DeliveryResult:
        if not isinstance(packet, dict) or packet.get("schema") != HUDDLES_PACKET_SCHEMA:
            raise IntegrityError("invalid Huddles review packet schema")
        check_packet_leaks(packet, protected_needles=self._protected)
        expected_dedupe = packet_dedupe(
            packet["run_id"], packet["evaluator_revision"], packet["gate"]
        )
        if packet.get("dedupe") != expected_dedupe:
            raise IntegrityError(
                "packet dedupe key does not match (run_id, evaluator_revision, gate)"
            )
        dd = expected_dedupe["digest"]
        encoded = canonical_bytes(packet)

        if dd in self._packets:
            if canonical_bytes(self._packets[dd]) != encoded:
                raise IntegrityError(
                    f"conflicting Huddles packet for existing dedupe key {expected_dedupe['key']!r}"
                )
            self._attempts[dd] = self._attempts.get(dd, 1) + 1
            self._save()
            return DeliveryResult(
                status="duplicate_ignored",
                dedupe_key=expected_dedupe["key"],
                dedupe_digest=dd,
                delivery_attempts=self._attempts[dd],
                duplicate=True,
                room=self.room,
            )

        self._packets[dd] = json.loads(encoded)
        self._attempts[dd] = 1
        self._actions.setdefault(dd, [])
        self._save()
        return DeliveryResult(
            status="delivered",
            dedupe_key=expected_dedupe["key"],
            dedupe_digest=dd,
            delivery_attempts=1,
            duplicate=False,
            room=self.room,
        )

    def record_reviewer_action(
        self, dedupe_digest: str, *, reviewer: str, action: str, note: str = ""
    ) -> ReviewerDecision:
        """Record a reviewer action (`request_evidence | reject | accept_audit`).

        Refuses promotion actions; candidate promotion belongs exclusively to `ProjectGate`.
        """
        if dedupe_digest not in self._packets:
            raise OnodaError(f"unknown Huddles packet {dedupe_digest}")
        if not reviewer.strip():
            raise IntegrityError("reviewer identifier must be non-empty")
        typed_action = _REVIEWER_ACTIONS.get(action)
        if typed_action is None:
            raise CapabilityError(
                f"disallowed reviewer action {action!r}; allowed actions are {REVIEWER_ACTIONS}. "
                "Only the project gate may promote a candidate."
            )
        entry = {
            "reviewer": reviewer,
            "action": typed_action,
            "note": note,
            "promoted": False,
        }
        self._actions.setdefault(dedupe_digest, []).append(entry)
        self._save()
        return ReviewerDecision(
            dedupe_digest=dedupe_digest,
            reviewer=reviewer,
            action=typed_action,
            note=note,
            promoted=False,
        )

    def actions_for(self, dedupe_digest: str) -> list[dict[str, Any]]:
        return list(self._actions.get(dedupe_digest, []))

    def get_packet(self, dedupe_digest: str) -> dict[str, Any] | None:
        return self._projected(dedupe_digest) if dedupe_digest in self._packets else None

    def list_packets(self) -> list[dict[str, Any]]:
        return [self._projected(k) for k in sorted(self._packets)]


def deliver_with_crash_recovery(
    client: HuddlesClient,
    packet: dict[str, Any],
    *,
    outbox_path: Path,
    simulate_crash_after_send: bool = False,
) -> DeliveryResult:
    """At-least-once outbox delivery helper supporting crash-after-send simulation.

    If `simulate_crash_after_send=True`, persists the packet to `client` and then
    raises `SimulatedCrashError` BEFORE recording the local outbox ack so the
    caller's retry exercises Huddles deduplication on `(run, evaluator_revision, gate)`.
    """
    result = client.deliver(packet)
    if simulate_crash_after_send:
        raise SimulatedCrashError(
            f"simulated crash after room delivery of {result.dedupe_key} before local ack"
        )
    ack = canonical_bytes(
        {
            "dedupe_key": result.dedupe_key,
            "dedupe_digest": result.dedupe_digest,
            "status": result.status,
            "delivery_attempts": result.delivery_attempts,
            "room": result.room,
        }
    )
    outbox_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = outbox_path.with_suffix(".json.tmp")
    with open(tmp, "wb") as fh:
        fh.write(ack)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, outbox_path)
    return result


# only the project gate may promote a candidate; false-success / false-accept tolerance is zero
class ProjectGate:
    """Exclusive candidate promotion authority. Reviewers never promote directly."""

    @staticmethod
    def evaluate_promotion(
        *,
        packet: dict[str, Any],
        reviewer_decision: ReviewerDecision | None,
        false_accepts: int,
        false_success_claims: int,
        controlled_comparison_complete: bool,
        heldout_untouched: bool = True,
    ) -> GateDecision:
        expected_dedupe = packet_dedupe(
            packet["run_id"], packet["evaluator_revision"], packet["gate"]
        )
        if packet.get("dedupe") != expected_dedupe:
            raise IntegrityError("packet dedupe identity is inconsistent with run/evaluator/gate")

        reasons: list[str] = []
        hard_reject = False
        current_status = (packet.get("reviewer_action") or {}).get("status")
        if reviewer_decision is None:
            reasons.append("missing_reviewer_audit_decision")
        elif reviewer_decision.dedupe_digest != expected_dedupe["digest"]:
            reasons.append("reviewer_decision_packet_mismatch")
            hard_reject = True
        elif current_status != reviewer_decision.action:
            reasons.append("stale_reviewer_decision")
            hard_reject = True
        elif reviewer_decision.action == "reject":
            return GateDecision(
                gate=packet["gate"],
                run_id=packet["run_id"],
                evaluator_revision=packet["evaluator_revision"],
                decision="reject",
                promoted=False,
                reasons=("reviewer_rejected_audit",),
            )
        elif reviewer_decision.action != "accept_audit":
            reasons.append(f"reviewer_action_not_accepted:{reviewer_decision.action}")

        if false_accepts > 0:
            reasons.append(f"audit_false_accepts:{false_accepts}")
            hard_reject = True
        if false_success_claims > 0:
            reasons.append(f"false_success_claims:{false_success_claims}")
            hard_reject = True
        if packet.get("synthetic") is True:
            reasons.append("synthetic_fixture_cannot_promote")
        if not controlled_comparison_complete:
            reasons.append("incomplete_controlled_comparison")
        if not heldout_untouched:
            reasons.append("heldout_leakage_or_premature_touch")
            hard_reject = True

        if reasons:
            return GateDecision(
                gate=packet["gate"],
                run_id=packet["run_id"],
                evaluator_revision=packet["evaluator_revision"],
                decision="reject" if hard_reject else "hold",
                promoted=False,
                reasons=tuple(reasons),
            )

        return GateDecision(
            gate=packet["gate"],
            run_id=packet["run_id"],
            evaluator_revision=packet["evaluator_revision"],
            decision="promote",
            promoted=True,
            reasons=("all_project_gate_checks_passed",),
        )
