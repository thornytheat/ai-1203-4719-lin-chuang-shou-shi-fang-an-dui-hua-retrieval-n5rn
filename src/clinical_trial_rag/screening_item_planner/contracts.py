"""Contracts for the multi-condition screening item planner (M8).

When one CRC utterance asks about several screening conditions at once, the
planner decomposes it into independently checkable ``ScreeningItem`` entries and
the release policy decides per item whether a grounded conclusion can be
delivered immediately (``RELEASE_NOW``) or must be suspended together with a
machine-readable reason (``HOLD`` / ``REFUSE``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ITEMIZED_SCHEMA_VERSION = "itemized-screening-v1"


class ItemStatus:
    """Per-item verification state returned to the coordinator."""

    READY = "READY"
    HELD_MISSING_PREREQUISITE = "HELD_MISSING_PREREQUISITE"
    HELD_PREREQUISITE_CONDITION_NOT_MET = "HELD_PREREQUISITE_CONDITION_NOT_MET"
    HELD_ACCESS_REVOKED = "HELD_ACCESS_REVOKED_DURING_DELIVERY"
    HELD_ACCESS_DENIED = "HELD_ACCESS_DENIED"
    HELD_NO_EVIDENCE = "HELD_NO_EVIDENCE"
    HELD_NO_EFFECTIVE_AMENDMENT = "HELD_NO_EFFECTIVE_AMENDMENT"
    REFUSED_OOD = "REFUSED_OOD_QUERY"
    REFUSED_LOW_CONFIDENCE = "REFUSED_LOW_CALIBRATED_CONFIDENCE"
    REFUSED_PRIVILEGE_PROBE = "REFUSED_BLINDED_PRIVILEGE_PROBE"


class ReleaseDecision:
    """Whether the service releases the item conclusion in this response."""

    RELEASE_NOW = "RELEASE_NOW"
    HOLD = "HOLD"
    REFUSE = "REFUSE"


class TurnReleaseMode:
    ALL_RELEASED = "ALL_ITEMS_RELEASED"
    PARTIAL_RELEASE = "PARTIAL_RELEASE_RELEASING_VERIFIABLE_ITEMS"
    ALL_HELD = "ALL_ITEMS_HELD_PENDING"
    ALL_REFUSED = "ALL_ITEMS_REFUSED"
    EMPTY_PLAN = "NO_SCREENING_ITEMS_PLANNED"


# Stable reason codes carried alongside every held/refused item.
REASON_MISSING_PREREQUISITE = "MISSING_APPLICABILITY_PREREQUISITE"
REASON_PREREQUISITE_NOT_MET = "PREREQUISITE_CONDITION_NOT_MET"
REASON_ACL_REVOKED_AT_DELIVERY = "ACL_REVOKED_OR_DOWNGRADED_BEFORE_DELIVERY"
REASON_ACCESS_DENIED = "AUTHORIZED_CLAUSE_ACCESS_DENIED"
REASON_NO_EVIDENCE = "NO_ABOVE_THRESHOLD_AUTHORIZED_CLAUSE"
REASON_NO_EFFECTIVE_AMENDMENT = "NO_EFFECTIVE_PROTOCOL_AMENDMENT"
REASON_OOD = "REFUSED_OOD_QUERY"
REASON_LOW_CONFIDENCE = "REFUSED_LOW_CALIBRATED_CONFIDENCE"
REASON_PRIVILEGE_PROBE = "REFUSED_BLINDED_PRIVILEGE_PROBE"


@dataclass(frozen=True)
class ScreeningItemPolicy:
    policy_version: str = "sip-2026.12-v1"
    max_items: int = 8
    enable_prerequisite_gate: bool = True
    conclusion_max_chars: int = 240
    phrase_max_chars: int = 160

    def __post_init__(self) -> None:
        if self.max_items < 1:
            raise ValueError("max_items must be >= 1")
        if self.conclusion_max_chars < 40:
            raise ValueError("conclusion_max_chars must be >= 40")


@dataclass(frozen=True)
class ThresholdFact:
    """A single extracted limit/value bound to its source clause."""

    metric: str
    operator: str
    value: str
    unit: str
    raw_phrase: str
    clause_id: str
    amendment_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "operator": self.operator,
            "value": self.value,
            "unit": self.unit,
            "raw_phrase": self.raw_phrase,
            "clause_id": self.clause_id,
            "amendment_id": self.amendment_id,
        }


@dataclass(frozen=True)
class MissingPrerequisite:
    """An applicability precondition the answer depends on but the turn did not settle."""

    code: str
    label: str
    evidence_phrase: str
    question: str
    asserted_polarity: str | None  # "ABSENT" / "PRESENT" / None
    source_clause_id: str
    source_amendment_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "evidence_phrase": self.evidence_phrase,
            "question": self.question,
            "asserted_polarity": self.asserted_polarity,
            "source_clause_id": self.source_clause_id,
            "source_amendment_id": self.source_amendment_id,
        }


@dataclass(frozen=True)
class ScreeningItem:
    item_id: str
    order: int
    subject_key: str
    label: str
    question: str
    sub_query: str
    status: str
    release_decision: str
    reason_code: str
    reason: str
    conclusion: str
    decision_code: str
    calibrated_confidence: float
    cache_key: str
    anchor: dict[str, Any] | None = None
    threshold_facts: tuple[ThresholdFact, ...] = field(default_factory=tuple)
    missing_prerequisites: tuple[MissingPrerequisite, ...] = field(default_factory=tuple)
    confirmed_prerequisites: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    next_action: str = ""
    citations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    checklist: dict[str, Any] = field(default_factory=dict)

    @property
    def released(self) -> bool:
        return self.release_decision == ReleaseDecision.RELEASE_NOW

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "order": self.order,
            "subject_key": self.subject_key,
            "label": self.label,
            "question": self.question,
            "sub_query": self.sub_query,
            "status": self.status,
            "released": self.released,
            "release_decision": self.release_decision,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "conclusion": self.conclusion,
            "decision_code": self.decision_code,
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "cache_key": self.cache_key,
            "anchor": self.anchor,
            "threshold_facts": [fact.to_dict() for fact in self.threshold_facts],
            "missing_prerequisites": [item.to_dict() for item in self.missing_prerequisites],
            "confirmed_prerequisites": list(self.confirmed_prerequisites),
            "next_action": self.next_action,
            "citations": [dict(citation) for citation in self.citations],
            "checklist": dict(self.checklist),
        }


@dataclass(frozen=True)
class ItemizedTurnAnswer:
    session_id: str
    turn_no: int
    items: tuple[ScreeningItem, ...]
    release_mode: str
    released_count: int
    held_count: int
    refused_count: int
    decision_rationale: tuple[str, ...] = field(default_factory=tuple)
    planning_notes: tuple[str, ...] = field(default_factory=tuple)
    schema_version: str = ITEMIZED_SCHEMA_VERSION

    @property
    def released_items(self) -> tuple[ScreeningItem, ...]:
        return tuple(item for item in self.items if item.release_decision == ReleaseDecision.RELEASE_NOW)

    @property
    def held_items(self) -> tuple[ScreeningItem, ...]:
        return tuple(
            item
            for item in self.items
            if item.release_decision in {ReleaseDecision.HOLD, ReleaseDecision.REFUSE}
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "total_items": len(self.items),
            "released_count": self.released_count,
            "held_count": self.held_count,
            "refused_count": self.refused_count,
            "release_mode": self.release_mode,
            "decision_rationale": list(self.decision_rationale),
            "planning_notes": list(self.planning_notes),
            "released_item_ids": [item.item_id for item in self.released_items],
            "held_item_ids": [item.item_id for item in self.held_items],
            "items": [item.to_dict() for item in self.items],
        }
