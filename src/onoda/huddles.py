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
  action log with a 1-based `action_seq` and project the latest status + seq on
  read (reviewers never promote; only `ProjectGate` may promote, bound to the
  exact `dedupe_digest` and latest `action_seq`).
- Protected reference material is refused if it appears in raw, ASCII/UTF-8
  JSON-escaped, canonicalized JSON, or bare/uppercase hex digest form.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Literal, Protocol

import rfc8785

from onoda.canonical import _MAX_SAFE_INT, canonical_bytes, digest_of, sha256_digest
from onoda.errors import CapabilityError, IntegrityError, OnodaError, VisibilityError

HUDDLES_PACKET_SCHEMA = "onoda.huddles-review-packet/1"
SHARED_MAPPING_SCHEMA = "onoda.huddles-shared-mapping/1"
WADE_OUTCOMES_EXPORT_SCHEMA_VERSION = "huddles.analytics.outcomes.export/1"
MICRODOLLARS_PER_USD = 1_000_000
DEFAULT_FOLLOWUP_DAYS = 7
ReviewerAction = Literal["request_evidence", "reject", "accept_audit"]
OutcomeVerdict = Literal["unknown", "rejected", "accepted", "invalidated"]
OutcomeFindingStatus = Literal["unknown", "rejected", "accepted", "invalidated", "conflicted"]
OutcomeFollowupStatus = Literal[
    "not_applicable", "pending", "confirmed", "missing_observation", "reversed"
]
_REVIEWER_ACTIONS: dict[str, ReviewerAction] = {
    "request_evidence": "request_evidence",
    "reject": "reject",
    "accept_audit": "accept_audit",
}
REVIEWER_ACTIONS: tuple[ReviewerAction, ...] = tuple(_REVIEWER_ACTIONS.values())
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_HUDDLES_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_INSTANT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z")
_COST_BASES = frozenset({"billed", "estimated", "unpriced"})
_LINKAGES = frozenset({"linked", "unlinked"})
_FINDING_STATUSES = frozenset({"unknown", "rejected", "accepted", "invalidated", "conflicted"})
_FOLLOWUP_STATUSES = frozenset(
    {"not_applicable", "pending", "confirmed", "missing_observation", "reversed"}
)


class SimulatedCrashError(OnodaError):
    """Raised in crash-recovery dry runs after room persistence and before caller ack."""


def packet_dedupe(run_id: str, evaluator_revision: str, gate: str) -> dict[str, str]:
    """Deterministic deduplication identity on `(run_id, evaluator_revision, gate)`."""
    if not (
        isinstance(run_id, str)
        and isinstance(evaluator_revision, str)
        and isinstance(gate, str)
        and run_id.strip()
        and evaluator_revision.strip()
        and gate.strip()
    ):
        raise IntegrityError("run_id, evaluator_revision, and gate must be non-empty strings")
    key = f"{run_id}|{evaluator_revision}|{gate}"
    digest = digest_of({"run_id": run_id, "evaluator_revision": evaluator_revision, "gate": gate})
    return {
        "run_id": run_id,
        "evaluator_revision": evaluator_revision,
        "gate": gate,
        "key": key,
        "digest": digest,
    }


def _add_unique(out: list[bytes], item: bytes) -> None:
    if item and item not in out:
        out.append(item)


def _needle_variants(needle: bytes | str) -> list[bytes]:
    """Raw, UTF-8/ASCII JSON-escaped, canonical-JSON, and bare-hex digest variants."""
    raw = needle.encode("utf-8") if isinstance(needle, str) else needle
    if not raw:
        return []
    variants: list[bytes] = []
    _add_unique(variants, raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return variants

    for ensure_ascii in (False, True):
        escaped = json.dumps(text, ensure_ascii=ensure_ascii).encode("utf-8")[1:-1]
        _add_unique(variants, escaped)

    # Bare and uppercase hex variants for sha256 digests.
    maybe_hex = text[7:] if text.startswith("sha256:") else text
    if _HEX64.fullmatch(maybe_hex):
        _add_unique(variants, maybe_hex.lower().encode("utf-8"))
        _add_unique(variants, maybe_hex.upper().encode("utf-8"))

    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, (dict, list)):
        try:
            canon = canonical_bytes(parsed)
        except Exception:
            canon = None
        if canon:
            _add_unique(variants, canon)
            canon_text = canon.decode("utf-8")
            for ensure_ascii in (False, True):
                _add_unique(
                    variants,
                    json.dumps(canon_text, ensure_ascii=ensure_ascii).encode("utf-8")[1:-1],
                )
        # Catch individual reference rows, labels, and energy_ev pairs from VteReferences JSON.
        if isinstance(parsed, dict) and isinstance(parsed.get("rows"), list):
            for row in parsed["rows"]:
                if not isinstance(row, dict):
                    continue
                label = row.get("label")
                if isinstance(label, str) and len(label) >= 4:
                    _add_unique(variants, label.encode("utf-8"))
                    _add_unique(
                        variants, json.dumps(label, ensure_ascii=True).encode("utf-8")[1:-1]
                    )
                energy = row.get("energy_ev")
                if isinstance(energy, str) and energy:
                    pair = f'"energy_ev":"{energy}"'
                    _add_unique(variants, pair.encode("utf-8"))
                    _add_unique(variants, json.dumps(pair, ensure_ascii=True).encode("utf-8")[1:-1])
    return variants


def _leaf_strings(value: Any) -> list[bytes]:
    out: list[bytes] = []

    def walk(item: Any) -> None:
        if isinstance(item, str):
            out.append(item.encode("utf-8"))
        elif isinstance(item, dict):
            for k, v in item.items():
                walk(k)
                walk(v)
        elif isinstance(item, list):
            for v in item:
                walk(v)

    walk(value)
    return out


# review packets never carry protected references or credentials (evaluator-isolation)
def check_packet_leaks(
    packet: dict[str, Any],
    *,
    protected_needles: Iterable[bytes | str] = (),
    allow_floats: bool = False,
) -> None:
    """Fail closed if any protected reference bytes or secret strings appear in `packet`."""
    raw = rfc8785.dumps(packet) if allow_floats else canonical_bytes(packet)
    raw_ascii = json.dumps(packet, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    leaves = _leaf_strings(packet)
    compact_leaves = [re.sub(rb"\s+", b"", leaf) for leaf in leaves]
    haystacks = [raw, raw_ascii, *leaves, *compact_leaves]
    for needle in protected_needles:
        for variant in _needle_variants(needle):
            if any(variant in h for h in haystacks):
                raise VisibilityError(
                    "protected reference or secret material leaked into Huddles packet"
                )


def _validate_delivered_packet(
    packet: Any, *, protected_needles: Iterable[bytes | str] = ()
) -> dict[str, str]:
    """Validate structure, immutable initial reviewer_action, dedupe, and leak isolation."""
    if not isinstance(packet, dict) or packet.get("schema") != HUDDLES_PACKET_SCHEMA:
        raise IntegrityError("invalid Huddles review packet schema")
    if not isinstance(packet.get("synthetic"), bool) or not isinstance(packet.get("dry_run"), bool):
        raise IntegrityError("packet synthetic and dry_run fields must be booleans")
    ra = packet.get("reviewer_action")
    if (
        not isinstance(ra, dict)
        or ra.get("status") != "pending"
        or "action_seq" not in ra
        or type(ra["action_seq"]) is not int
        or ra["action_seq"] != 0
        or ra.get("can_reviewer_promote") is not False
        or ra.get("promotion_authority") != "project-gate-only"
        or ra.get("allowed_actions") != list(REVIEWER_ACTIONS)
    ):
        raise IntegrityError("delivered packet must carry canonical pending reviewer_action")
    check_packet_leaks(packet, protected_needles=protected_needles)
    run_id = packet.get("run_id")
    evaluator_revision = packet.get("evaluator_revision")
    gate = packet.get("gate")
    if not (
        isinstance(run_id, str) and isinstance(evaluator_revision, str) and isinstance(gate, str)
    ):
        raise IntegrityError("run_id, evaluator_revision, and gate must be strings")
    expected_dedupe = packet_dedupe(run_id, evaluator_revision, gate)
    if packet.get("dedupe") != expected_dedupe:
        raise IntegrityError("packet dedupe key does not match (run_id, evaluator_revision, gate)")
    return expected_dedupe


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
    room: str | None = None,
    policy_revision: str | None = None,
    event_time: str | None = None,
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
            "action_seq": 0,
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
    if room is not None:
        packet["room"] = room
    if policy_revision is not None:
        packet["policy_revision"] = policy_revision
    if event_time is not None:
        _check_instant(event_time, "event_time")
        packet["event_time"] = event_time
    _validate_delivered_packet(packet, protected_needles=protected_needles)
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
    action_seq: int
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
    and tracks reviewer actions separately, projecting the latest action status and
    1-based `action_seq` on read so crash-recovery retries always deduplicate cleanly.
    """

    def __init__(
        self,
        *,
        room: str = "local-mock://questdb-audit-dryrun",
        state_dir: Path | None = None,
        protected_needles: Iterable[bytes | str] = (),
    ) -> None:
        normalized_room = room.strip().lower()
        if not normalized_room.startswith("local-mock://"):
            raise CapabilityError("LocalMockHuddles only accepts local-mock:// room identifiers")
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
        try:
            data = json.loads(path.read_bytes())
        except ValueError as exc:
            raise IntegrityError("persisted Huddles mock room state is not valid JSON") from exc
        if not isinstance(data, dict):
            raise IntegrityError("persisted Huddles mock room state must be a JSON object")
        raw_packets = data.get("packets", {})
        raw_attempts = data.get("attempts", {})
        raw_actions = data.get("actions", {})
        if not (
            isinstance(raw_packets, dict)
            and isinstance(raw_attempts, dict)
            and isinstance(raw_actions, dict)
        ):
            raise IntegrityError("persisted Huddles mock room state has malformed sections")

        packets: dict[str, dict[str, Any]] = {}
        for dd, pkt in raw_packets.items():
            expected_dedupe = _validate_delivered_packet(pkt, protected_needles=self._protected)
            if dd != expected_dedupe["digest"]:
                raise IntegrityError(
                    f"persisted packet key {dd!r} disagrees with its dedupe digest"
                )
            packets[dd] = json.loads(canonical_bytes(pkt))

        attempts: dict[str, int] = {}
        for dd, count in raw_attempts.items():
            if dd not in packets or type(count) is not int or count < 1:
                raise IntegrityError(f"invalid persisted delivery attempt count for {dd!r}")
            attempts[dd] = count

        actions: dict[str, list[dict[str, Any]]] = {}
        for dd, entries in raw_actions.items():
            if dd not in packets or not isinstance(entries, list):
                raise IntegrityError(f"invalid persisted reviewer action list for {dd!r}")
            validated: list[dict[str, Any]] = []
            for idx, entry in enumerate(entries, start=1):
                if (
                    not isinstance(entry, dict)
                    or entry.get("action") not in _REVIEWER_ACTIONS
                    or not isinstance(entry.get("reviewer"), str)
                    or not entry["reviewer"].strip()
                    or not isinstance(entry.get("note", ""), str)
                    or entry.get("promoted") is not False
                    or "action_seq" not in entry
                    or type(entry["action_seq"]) is not int
                    or entry["action_seq"] != idx
                ):
                    raise IntegrityError(f"invalid persisted reviewer action entry for {dd!r}")
                validated.append(
                    {
                        "action_seq": idx,
                        "reviewer": entry["reviewer"],
                        "action": entry["action"],
                        "note": entry.get("note", ""),
                        "promoted": False,
                    }
                )
            actions[dd] = validated

        self._packets = packets
        self._attempts = attempts
        self._actions = actions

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
            pkt["reviewer_action"]["action_seq"] = actions[-1]["action_seq"]
        else:
            pkt["reviewer_action"]["action_seq"] = 0
        return pkt

    def deliver(self, packet: dict[str, Any]) -> DeliveryResult:
        expected_dedupe = _validate_delivered_packet(packet, protected_needles=self._protected)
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
        seq = len(self._actions.setdefault(dedupe_digest, [])) + 1
        entry = {
            "action_seq": seq,
            "reviewer": reviewer,
            "action": typed_action,
            "note": note,
            "promoted": False,
        }
        self._actions[dedupe_digest].append(entry)
        self._save()
        return ReviewerDecision(
            dedupe_digest=dedupe_digest,
            action_seq=seq,
            reviewer=reviewer,
            action=typed_action,
            note=note,
            promoted=False,
        )

    def actions_for(self, dedupe_digest: str) -> list[dict[str, Any]]:
        return [dict(e) for e in self._actions.get(dedupe_digest, [])]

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
        if not isinstance(packet, dict) or packet.get("schema") != HUDDLES_PACKET_SCHEMA:
            raise IntegrityError("invalid Huddles review packet schema")
        for key in ("run_id", "evaluator_revision", "gate"):
            if not isinstance(packet.get(key), str) or not packet[key]:
                raise IntegrityError(f"packet missing valid {key!r}")
        if (
            type(false_accepts) is not int
            or false_accepts < 0
            or type(false_success_claims) is not int
            or false_success_claims < 0
        ):
            raise IntegrityError("false_accepts and false_success_claims must be non-negative ints")
        expected_dedupe = packet_dedupe(
            packet["run_id"], packet["evaluator_revision"], packet["gate"]
        )
        if packet.get("dedupe") != expected_dedupe:
            raise IntegrityError("packet dedupe identity is inconsistent with run/evaluator/gate")
        ra = packet.get("reviewer_action")
        if not isinstance(ra, dict):
            raise IntegrityError("packet reviewer_action must be a mapping")

        reasons: list[str] = []
        hard_reject = False
        current_status = ra.get("status")
        current_seq = ra.get("action_seq")
        if reviewer_decision is None:
            reasons.append("missing_reviewer_audit_decision")
        elif not isinstance(reviewer_decision, ReviewerDecision):
            raise IntegrityError("reviewer_decision must be a ReviewerDecision")
        elif reviewer_decision.promoted is not False:
            raise IntegrityError(
                "reviewer decision cannot carry promoted=True; only the project gate may promote"
            )
        elif reviewer_decision.dedupe_digest != expected_dedupe["digest"]:
            reasons.append("reviewer_decision_packet_mismatch")
            hard_reject = True
        elif (
            current_status != reviewer_decision.action
            or type(current_seq) is not int
            or type(reviewer_decision.action_seq) is not int
            or current_seq < 1
            or reviewer_decision.action_seq < 1
            or current_seq != reviewer_decision.action_seq
        ):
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
        # Fail closed unless packet explicitly certifies synthetic=False.
        if packet.get("synthetic") is not False:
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


# ------------------------------------------------ Thread 02 / Wade shared-mapping export


def _check_instant(value: str, label: str) -> str:
    if not isinstance(value, str) or not _INSTANT_RE.fullmatch(value):
        raise IntegrityError(f"{label} must be an RFC 3339 UTC instant with 'Z' suffix")
    try:
        parsed = datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
    except ValueError as exc:
        raise IntegrityError(f"{label} is not a valid calendar instant: {value!r}") from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%S") != value[:19]:
        raise IntegrityError(f"{label} is not a normalized calendar instant: {value!r}")
    return value


def _check_huddles_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _HUDDLES_ID_RE.fullmatch(value):
        raise IntegrityError(f"{label} must match ^[A-Za-z0-9_-]{{1,128}}$; got {value!r}")
    return value


def _check_non_empty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise IntegrityError(f"{label} must be a non-empty single-line string")
    return value


def _check_non_neg_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 0 or value > _MAX_SAFE_INT:
        raise IntegrityError(f"{label} must be an int in [0, {_MAX_SAFE_INT}]")
    return value


def _check_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise IntegrityError(f"{label} must be a bool; got {value!r}")
    return value


_MAX_USD = Decimal(_MAX_SAFE_INT) / Decimal(MICRODOLLARS_PER_USD)


def usd_to_microdollars(value: str | Decimal | int | None) -> int | None:
    """Convert an exact USD decimal string to non-negative IEEE-754 safe integer microdollars."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, Decimal, int)):
        raise IntegrityError("USD spend must be a decimal string, Decimal, or int, never float")
    if isinstance(value, int):
        if value < 0 or value > _MAX_SAFE_INT // MICRODOLLARS_PER_USD:
            raise IntegrityError("USD spend integer out of IEEE-754 safe microdollar range")
        return value * MICRODOLLARS_PER_USD
    try:
        dec = value if isinstance(value, Decimal) else Decimal(value)
    except InvalidOperation as exc:
        raise IntegrityError(f"invalid USD spend {value!r}") from exc
    if not dec.is_finite():
        raise IntegrityError(f"non-finite USD spend {value!r}")
    if dec < 0:
        raise IntegrityError(f"negative USD spend {value!r}")
    if dec > _MAX_USD:
        raise IntegrityError(f"USD spend {value!r} exceeds IEEE-754 safe integer range")
    if dec != 0 and dec.adjusted() < -6:
        raise IntegrityError(f"USD spend {value!r} has sub-microdollar precision")
    prec = max(28, len(dec.as_tuple().digits) + 12)
    with localcontext() as ctx:
        ctx.prec = prec
        scaled = dec * MICRODOLLARS_PER_USD
        if scaled != int(scaled):
            raise IntegrityError(f"USD spend {value!r} has sub-microdollar precision")
        micro = int(scaled)
    if micro > _MAX_SAFE_INT:
        raise IntegrityError(f"USD spend {value!r} exceeds IEEE-754 safe integer range")
    return micro


def _validate_packet_decisions(
    packet: dict[str, Any],
    reviewer_decision: ReviewerDecision | None,
    gate_decision: GateDecision | None,
) -> None:
    if not isinstance(packet, dict) or packet.get("schema") != HUDDLES_PACKET_SCHEMA:
        raise IntegrityError("invalid Huddles review packet schema")
    for key in ("run_id", "evaluator_revision", "gate", "objective"):
        if not isinstance(packet.get(key), str) or not packet[key].strip():
            raise IntegrityError(f"packet missing valid {key!r}")
    disputed = packet.get("disputed_evidence_ids")
    if disputed is not None and not isinstance(disputed, (list, tuple)):
        raise IntegrityError("packet disputed_evidence_ids must be a list or tuple")
    expected_dedupe = packet_dedupe(packet["run_id"], packet["evaluator_revision"], packet["gate"])
    if packet.get("dedupe") != expected_dedupe:
        raise IntegrityError("packet dedupe identity is inconsistent with run/evaluator/gate")
    ra = packet.get("reviewer_action")
    if not isinstance(ra, dict):
        raise IntegrityError("packet reviewer_action must be a mapping")
    if reviewer_decision is not None:
        if not isinstance(reviewer_decision, ReviewerDecision):
            raise IntegrityError("reviewer_decision must be a ReviewerDecision")
        if reviewer_decision.promoted is not False:
            raise IntegrityError("reviewer decision cannot carry promoted=True")
        if reviewer_decision.dedupe_digest != expected_dedupe["digest"]:
            raise IntegrityError("reviewer_decision does not match packet dedupe digest")
        if (
            type(reviewer_decision.action_seq) is not int
            or reviewer_decision.action_seq < 1
            or ra.get("status") != reviewer_decision.action
            or type(ra.get("action_seq")) is not int
            or ra.get("action_seq") != reviewer_decision.action_seq
        ):
            raise IntegrityError("reviewer_decision is stale or inconsistent with packet state")
    if gate_decision is not None:
        if not isinstance(gate_decision, GateDecision):
            raise IntegrityError("gate_decision must be a GateDecision")
        if (
            gate_decision.run_id != packet["run_id"]
            or gate_decision.evaluator_revision != packet["evaluator_revision"]
            or gate_decision.gate != packet["gate"]
        ):
            raise IntegrityError("gate_decision does not match packet run/evaluator/gate")


def _outcome_verdict_from_action(
    reviewer_decision: ReviewerDecision | None, gate_decision: GateDecision | None
) -> OutcomeVerdict:
    if gate_decision is not None and gate_decision.decision == "reject":
        return "rejected"
    if reviewer_decision is None:
        return "unknown"
    if reviewer_decision.action == "accept_audit":
        return "accepted"
    if reviewer_decision.action == "reject":
        return "rejected"
    return "unknown"


def build_shared_outcome_mapping(
    *,
    packet: dict[str, Any],
    room: str,
    policy_revision: str,
    event_time: str,
    reviewer_decision: ReviewerDecision | None = None,
    gate_decision: GateDecision | None = None,
    protected_needles: Iterable[bytes | str] = (),
) -> dict[str, Any]:
    """Emit the 9-field temporary shared mapping from 00-Next-Arc until reconciled with 02."""
    _validate_packet_decisions(packet, reviewer_decision, gate_decision)
    _check_instant(event_time, "event_time")
    _check_non_empty_str(room, "room")
    _check_non_empty_str(policy_revision, "policy_revision")
    verdict = _outcome_verdict_from_action(reviewer_decision, gate_decision)
    record: dict[str, Any] = {
        "schema": SHARED_MAPPING_SCHEMA,
        "room": room,
        "objective": packet["objective"],
        "attempt": packet["run_id"],
        "parent_attempt": packet.get("parent_run_id"),
        "policy_revision": policy_revision,
        "evidence_reference": {
            "bundle_digest": packet.get("bundle_digest"),
            "disputed_evidence_ids": packet.get("disputed_evidence_ids", []),
            "replay_command": packet.get("replay_command"),
        },
        "evaluator_revision": packet["evaluator_revision"],
        "verdict": verdict,
        "event_time": event_time,
    }
    check_packet_leaks(record, protected_needles=protected_needles)
    return record


@dataclass(frozen=True)
class WadeOutcomeInput:
    """One verified audit arm row destined for `huddles.analytics.outcomes.export/1`."""

    objective_id: str
    assignment_id: str
    room_id: str
    arm_id: str
    route: str
    policy_revision: str
    assigned_at: str
    task_family: str = "questdb-vte-audit"
    room_name: str | None = None
    linkage: Literal["linked", "unlinked"] = "linked"
    shadow: bool = True
    attempt_count: int = 1
    turn_attempt_count: int = 1
    wakes_without_turn: int = 0
    model_paths: tuple[tuple[str, ...], ...] = ()
    billed_microdollars: int = 0
    estimated_microdollars: int = 0
    priced_attempts: int = 0
    unpriced_attempts: int = 0
    assigned: bool = True
    attempted: bool = True
    finished: bool = True
    independently_accepted: bool = False
    still_valid_at_day_7: bool = False
    verdict_status: OutcomeFindingStatus = "unknown"
    followup_status: OutcomeFollowupStatus = "not_applicable"
    accepted_at: str | None = None
    followup_due_at: str | None = None
    reversed_at: str | None = None
    unique_findings: int = 0
    defect_keys: tuple[str, ...] = ()
    active_human_minutes: int | None = None
    human_interventions: int = 0
    waiting_on_human_ms: int = 0


def wade_outcome_from_packet(
    *,
    packet: dict[str, Any],
    objective_id: str,
    assignment_id: str,
    room_id: str,
    arm_id: str,
    route: str,
    policy_revision: str,
    assigned_at: str,
    reviewer_decision: ReviewerDecision | None = None,
    gate_decision: GateDecision | None = None,
    room_name: str | None = None,
    task_family: str = "questdb-vte-audit",
    shadow: bool = True,
    model_path: Sequence[str] = (),
    cost_basis: Literal["billed", "estimated", "unpriced"] = "billed",
    accepted_at: str | None = None,
    followup_due_at: str | None = None,
    defect_keys: Sequence[str] = (),
) -> WadeOutcomeInput:
    """Project an Onoda Huddles review packet into a Thread 02 `WadeOutcomeInput` row."""
    _validate_packet_decisions(packet, reviewer_decision, gate_decision)
    _check_huddles_id(room_id, "room_id")
    _check_instant(assigned_at, "assigned_at")
    if cost_basis not in _COST_BASES:
        raise IntegrityError(f"cost_basis must be one of {sorted(_COST_BASES)}; got {cost_basis!r}")
    verdict = _outcome_verdict_from_action(reviewer_decision, gate_decision)
    independently_accepted = verdict == "accepted"
    followup_status: OutcomeFollowupStatus = (
        "pending" if independently_accepted else "not_applicable"
    )
    costs = packet.get("costs")
    if costs is not None and not isinstance(costs, dict):
        raise IntegrityError("packet costs must be a mapping")
    spend = usd_to_microdollars((costs or {}).get("agent_cost_usd"))
    if cost_basis == "unpriced" or spend is None:
        billed, estimated, priced, unpriced = 0, 0, 0, 1
    elif cost_basis == "billed":
        billed, estimated, priced, unpriced = spend, 0, 1, 0
    else:
        billed, estimated, priced, unpriced = 0, spend, 1, 0
    keys = tuple(defect_keys) or tuple(
        f"{item.get('claim_tag', 'claim')}:{item.get('cited_job_id', 'unknown')}"
        for item in packet.get("disputed_evidence_ids", [])
        if isinstance(item, dict)
    )
    return WadeOutcomeInput(
        objective_id=objective_id,
        assignment_id=assignment_id,
        room_id=room_id,
        room_name=room_name,
        task_family=task_family,
        linkage="linked",
        arm_id=arm_id,
        route=route,
        policy_revision=policy_revision,
        shadow=shadow,
        assigned_at=assigned_at,
        attempt_count=1,
        turn_attempt_count=1,
        wakes_without_turn=0,
        model_paths=(tuple(model_path),),
        billed_microdollars=billed,
        estimated_microdollars=estimated,
        priced_attempts=priced,
        unpriced_attempts=unpriced,
        assigned=True,
        attempted=True,
        finished=True,
        independently_accepted=independently_accepted,
        still_valid_at_day_7=False,
        verdict_status=verdict,
        followup_status=followup_status,
        accepted_at=accepted_at if independently_accepted else None,
        followup_due_at=followup_due_at if independently_accepted else None,
        unique_findings=len(keys),
        defect_keys=keys,
        human_interventions=1 if reviewer_decision is not None else 0,
        waiting_on_human_ms=0,
    )


def _ratio(num: int, den: int) -> int | float:
    if den == 0 or num == den:
        return 1
    if num == 0:
        return 0
    return num / den


def _wade_row_json_schema() -> dict[str, Any]:
    non_empty_str = {"type": "string", "minLength": 1}
    non_neg_int = {"type": "integer", "minimum": 0, "maximum": _MAX_SAFE_INT}
    instant = {
        "type": "string",
        "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$",
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://huddles.dev/schemas/analytics/wade-outcomes-row/v1.json",
        "title": "Wade verified outcomes export row",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "schema_version": {"const": WADE_OUTCOMES_EXPORT_SCHEMA_VERSION},
            "objective_id": non_empty_str,
            "assignment_id": non_empty_str,
            "room_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,128}$"},
            "room_name": non_empty_str,
            "task_family": non_empty_str,
            "linkage": {"enum": ["linked", "unlinked"]},
            "arm_id": non_empty_str,
            "route": non_empty_str,
            "policy_revision": non_empty_str,
            "shadow": {"type": "boolean"},
            "assigned_at": instant,
            "window_start": instant,
            "window_end": instant,
            "attempt_count": non_neg_int,
            "turn_attempt_count": non_neg_int,
            "wakes_without_turn": non_neg_int,
            "model_paths": {"type": "array", "items": {"type": "array", "items": non_empty_str}},
            "known_spend_microdollars": non_neg_int,
            "billed_microdollars": non_neg_int,
            "estimated_microdollars": non_neg_int,
            "priced_attempts": non_neg_int,
            "unpriced_attempts": non_neg_int,
            "assigned": {"type": "boolean"},
            "attempted": {"type": "boolean"},
            "finished": {"type": "boolean"},
            "independently_accepted": {"type": "boolean"},
            "still_valid_at_day_7": {"type": "boolean"},
            "verdict_status": {"enum": sorted(_FINDING_STATUSES)},
            "followup_status": {"enum": sorted(_FOLLOWUP_STATUSES)},
            "accepted_at": instant,
            "followup_due_at": instant,
            "reversed_at": instant,
            "unique_findings": non_neg_int,
            "defect_keys": {"type": "array", "items": non_empty_str},
            "active_human_minutes": non_neg_int,
            "human_interventions": non_neg_int,
            "waiting_on_human_ms": non_neg_int,
        },
        "required": [
            "schema_version",
            "objective_id",
            "assignment_id",
            "room_id",
            "task_family",
            "linkage",
            "arm_id",
            "route",
            "policy_revision",
            "shadow",
            "assigned_at",
            "attempt_count",
            "turn_attempt_count",
            "wakes_without_turn",
            "model_paths",
            "known_spend_microdollars",
            "billed_microdollars",
            "estimated_microdollars",
            "priced_attempts",
            "unpriced_attempts",
            "assigned",
            "attempted",
            "finished",
            "independently_accepted",
            "still_valid_at_day_7",
            "verdict_status",
            "followup_status",
            "unique_findings",
            "defect_keys",
            "human_interventions",
            "waiting_on_human_ms",
        ],
    }


def build_wade_outcomes_export(
    outcomes: Sequence[WadeOutcomeInput],
    *,
    snapshot_at: str,
    as_of: str,
    since: str,
    followup_days: int = DEFAULT_FOLLOWUP_DAYS,
    truncated: bool = False,
    protected_needles: Iterable[bytes | str] = (),
) -> dict[str, Any]:
    """Build a Thread 02 `huddles.analytics.outcomes.export/1` snapshot for Wade.

    Matches `WadeOutcomeExportSchema` in `vu1n/huddles-up#577` (exact integer
    microdollars, separate `task_family`, ranking suppression on unpriced or
    truncated cohorts, SHA-256 digest over RFC 8785 canonical payload).
    """
    _check_instant(snapshot_at, "snapshot_at")
    _check_instant(as_of, "as_of")
    _check_instant(since, "since")
    _check_non_neg_int(followup_days, "followup_days")
    _check_bool(truncated, "truncated")

    rows: list[dict[str, Any]] = []
    for item in outcomes:
        _check_non_empty_str(item.objective_id, "objective_id")
        _check_non_empty_str(item.assignment_id, "assignment_id")
        _check_huddles_id(item.room_id, "room_id")
        _check_non_empty_str(item.task_family, "task_family")
        _check_non_empty_str(item.arm_id, "arm_id")
        _check_non_empty_str(item.route, "route")
        _check_non_empty_str(item.policy_revision, "policy_revision")
        if item.linkage not in _LINKAGES:
            raise IntegrityError(f"invalid linkage {item.linkage!r}")
        if item.verdict_status not in _FINDING_STATUSES:
            raise IntegrityError(f"invalid verdict_status {item.verdict_status!r}")
        if item.followup_status not in _FOLLOWUP_STATUSES:
            raise IntegrityError(f"invalid followup_status {item.followup_status!r}")
        _check_instant(item.assigned_at, "assigned_at")
        if item.room_name is not None:
            _check_non_empty_str(item.room_name, "room_name")
        if item.accepted_at is not None:
            _check_instant(item.accepted_at, "accepted_at")
        if item.followup_due_at is not None:
            _check_instant(item.followup_due_at, "followup_due_at")
        if item.reversed_at is not None:
            _check_instant(item.reversed_at, "reversed_at")

        for b_name, b_val in (
            ("shadow", item.shadow),
            ("assigned", item.assigned),
            ("attempted", item.attempted),
            ("finished", item.finished),
            ("independently_accepted", item.independently_accepted),
            ("still_valid_at_day_7", item.still_valid_at_day_7),
        ):
            _check_bool(b_val, b_name)

        attempt_count = _check_non_neg_int(item.attempt_count, "attempt_count")
        turn_attempt_count = _check_non_neg_int(item.turn_attempt_count, "turn_attempt_count")
        wakes_without_turn = _check_non_neg_int(item.wakes_without_turn, "wakes_without_turn")
        billed_micro = _check_non_neg_int(item.billed_microdollars, "billed_microdollars")
        estimated_micro = _check_non_neg_int(item.estimated_microdollars, "estimated_microdollars")
        priced_attempts = _check_non_neg_int(item.priced_attempts, "priced_attempts")
        unpriced_attempts = _check_non_neg_int(item.unpriced_attempts, "unpriced_attempts")
        unique_findings = _check_non_neg_int(item.unique_findings, "unique_findings")
        human_interventions = _check_non_neg_int(item.human_interventions, "human_interventions")
        waiting_ms = _check_non_neg_int(item.waiting_on_human_ms, "waiting_on_human_ms")
        if item.active_human_minutes is not None:
            _check_non_neg_int(item.active_human_minutes, "active_human_minutes")
        if priced_attempts + unpriced_attempts != attempt_count:
            raise IntegrityError(
                "priced_attempts + unpriced_attempts must equal attempt_count "
                f"({priced_attempts} + {unpriced_attempts} != {attempt_count})"
            )
        if turn_attempt_count > attempt_count:
            raise IntegrityError("turn_attempt_count cannot exceed attempt_count")
        known_spend = _check_non_neg_int(billed_micro + estimated_micro, "known_spend_microdollars")
        if not isinstance(item.model_paths, (list, tuple)):
            raise IntegrityError("model_paths must be a list or tuple of paths")
        for path in item.model_paths:
            if not isinstance(path, (list, tuple)):
                raise IntegrityError("each model_paths entry must be a list or tuple of strings")
            for step in path:
                _check_non_empty_str(step, "model_paths[]")
        if not isinstance(item.defect_keys, (list, tuple)):
            raise IntegrityError("defect_keys must be a list or tuple of strings")
        for dk in item.defect_keys:
            _check_non_empty_str(dk, "defect_keys[]")

        row: dict[str, Any] = {
            "schema_version": WADE_OUTCOMES_EXPORT_SCHEMA_VERSION,
            "objective_id": item.objective_id,
            "assignment_id": item.assignment_id,
            "room_id": item.room_id,
            "task_family": item.task_family,
            "linkage": item.linkage,
            "arm_id": item.arm_id,
            "route": item.route,
            "policy_revision": item.policy_revision,
            "shadow": item.shadow,
            "assigned_at": item.assigned_at,
            "attempt_count": attempt_count,
            "turn_attempt_count": turn_attempt_count,
            "wakes_without_turn": wakes_without_turn,
            "model_paths": [list(p) for p in item.model_paths],
            "known_spend_microdollars": known_spend,
            "billed_microdollars": billed_micro,
            "estimated_microdollars": estimated_micro,
            "priced_attempts": priced_attempts,
            "unpriced_attempts": unpriced_attempts,
            "assigned": item.assigned,
            "attempted": item.attempted,
            "finished": item.finished,
            "independently_accepted": item.independently_accepted,
            "still_valid_at_day_7": item.still_valid_at_day_7,
            "verdict_status": item.verdict_status,
            "followup_status": item.followup_status,
            "unique_findings": unique_findings,
            "defect_keys": list(item.defect_keys),
            "human_interventions": human_interventions,
            "waiting_on_human_ms": waiting_ms,
        }
        if item.room_name is not None:
            row["room_name"] = item.room_name
        if item.accepted_at is not None:
            row["accepted_at"] = item.accepted_at
        if item.followup_due_at is not None:
            row["followup_due_at"] = item.followup_due_at
        if item.reversed_at is not None:
            row["reversed_at"] = item.reversed_at
        if item.active_human_minutes is not None:
            row["active_human_minutes"] = item.active_human_minutes
        rows.append(row)

    rows.sort(key=lambda r: (r["objective_id"], r["room_id"], r["assignment_id"], r["arm_id"]))

    total_assignments = len({(r["room_id"], r["assignment_id"]) for r in rows})
    linked_assignments = len(
        {(r["room_id"], r["assignment_id"]) for r in rows if r["linkage"] == "linked"}
    )
    unlinked_assignments = total_assignments - linked_assignments
    total_attempts = _check_non_neg_int(sum(r["attempt_count"] for r in rows), "total_attempts")
    priced_attempts = _check_non_neg_int(sum(r["priced_attempts"] for r in rows), "priced_attempts")
    unpriced_attempts = _check_non_neg_int(
        sum(r["unpriced_attempts"] for r in rows), "unpriced_attempts"
    )
    wakes_without_turn = _check_non_neg_int(
        sum(r["wakes_without_turn"] for r in rows), "wakes_without_turn"
    )
    turn_attempts = _check_non_neg_int(sum(r["turn_attempt_count"] for r in rows), "turn_attempts")
    billed_total = _check_non_neg_int(
        sum(r["billed_microdollars"] for r in rows), "billed_turn_spend_microdollars"
    )
    estimated_total = _check_non_neg_int(
        sum(r["estimated_microdollars"] for r in rows), "estimated_turn_spend_microdollars"
    )
    total_spend = _check_non_neg_int(
        billed_total + estimated_total, "total_turn_spend_microdollars"
    )

    suppression_reasons: list[str] = []
    if unpriced_attempts > 0:
        suppression_reasons.append("unpriced_attempts")
    if truncated:
        suppression_reasons.append("truncated_input")

    coverage = {
        "total_assignments": total_assignments,
        "linked_assignments": linked_assignments,
        "unlinked_assignments": unlinked_assignments,
        "linkage_coverage": _ratio(linked_assignments, total_assignments),
        "total_attempts": total_attempts,
        "priced_attempts": priced_attempts,
        "unpriced_attempts": unpriced_attempts,
        "pricing_coverage": _ratio(priced_attempts, total_attempts),
        "wakes_without_turn": wakes_without_turn,
        "truncated": truncated,
        "cohort_complete": not truncated and unlinked_assignments == 0 and unpriced_attempts == 0,
    }
    reconciliation = {
        "turn_attempts": turn_attempts,
        "priced_turn_attempts": min(priced_attempts, turn_attempts),
        "billed_turn_spend_microdollars": billed_total,
        "estimated_turn_spend_microdollars": estimated_total,
        "total_turn_spend_microdollars": total_spend,
    }
    payload = {
        "schema_version": WADE_OUTCOMES_EXPORT_SCHEMA_VERSION,
        "snapshot_at": snapshot_at,
        "as_of": as_of,
        "since": since,
        "followup_days": followup_days,
        "ranking_suppressed": bool(suppression_reasons),
        "ranking_suppression_reasons": suppression_reasons,
        "coverage": coverage,
        "reconciliation": reconciliation,
        "rows": rows,
    }
    digest = sha256_digest(rfc8785.dumps(payload))
    export_doc = {**payload, "schema": _wade_row_json_schema(), "digest": digest}
    check_packet_leaks(export_doc, protected_needles=protected_needles, allow_floats=True)
    return export_doc
