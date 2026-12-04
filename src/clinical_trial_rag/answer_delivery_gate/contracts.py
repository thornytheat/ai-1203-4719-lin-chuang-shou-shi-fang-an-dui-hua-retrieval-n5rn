"""Contracts for the delivery-time authorization recheck gate (M9)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CitationDeliveryCheck:
    """Live authorization result for one cited clause at delivery time."""

    protocol_id: str
    amendment_id: str
    clause_id: str
    blinded_tier: str
    allowed: bool
    reason_code: str
    grant_version: int | None = None
    acl_digest: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.amendment_id, self.clause_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "blinded_tier": self.blinded_tier,
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "grant_version": self.grant_version,
            "acl_digest": self.acl_digest,
        }


@dataclass(frozen=True)
class QuarantinedCitation:
    protocol_id: str
    amendment_id: str
    clause_id: str
    blinded_tier: str
    reason_code: str
    reason: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.amendment_id, self.clause_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "blinded_tier": self.blinded_tier,
            "reason_code": self.reason_code,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DeliveryGateReport:
    """Result of re-validating every payload clause immediately before delivery."""

    session_id: str
    turn_no: int
    checked_at_utc: str
    protocol_id: str
    site_id: str
    user_id: str
    acl_digest_before: str
    acl_digest_after: str
    acl_changed: bool
    checks: tuple[CitationDeliveryCheck, ...] = field(default_factory=tuple)
    quarantined: tuple[QuarantinedCitation, ...] = field(default_factory=tuple)

    @property
    def enforced(self) -> bool:
        return True

    @property
    def allowed_keys(self) -> frozenset[tuple[str, str]]:
        return frozenset(check.key for check in self.checks if check.allowed)

    @property
    def quarantine_map(self) -> dict[tuple[str, str], dict[str, str]]:
        return {
            item.key: {"reason_code": item.reason_code, "reason": item.reason}
            for item in self.quarantined
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "enforced": self.enforced,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "checked_at_utc": self.checked_at_utc,
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "user_id": self.user_id,
            "acl_digest_before": self.acl_digest_before,
            "acl_digest_after": self.acl_digest_after,
            "acl_changed": self.acl_changed,
            "checked_clause_count": len(self.checks),
            "quarantined_count": len(self.quarantined),
            "checks": [check.to_dict() for check in self.checks],
            "quarantined": [item.to_dict() for item in self.quarantined],
        }
