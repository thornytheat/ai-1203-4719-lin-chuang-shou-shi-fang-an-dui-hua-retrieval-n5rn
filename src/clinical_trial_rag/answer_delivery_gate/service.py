"""M9: delivery-time authorization revalidation for concurrent ACL revocation.

Retrieval filters clauses under the grant state observed at query time.  In a
threaded server a grant update / revocation can commit while the answer is being
planned.  Immediately before the response (and the ledger receipt) is produced,
this gate re-evaluates *every clause that would appear in the payload* against
the current ``site_role_grants`` rows.  Any clause that is no longer authorized
is quarantined; the orchestrator then strips it from the aggregate brief, the
raw retrieval block and the itemized checklist, and downgrades the affected
items to a held state with the concrete reason.

The gate is deliberately read-only; the serialization boundary remains the
single place where the safety decision is enforced.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Sequence

from clinical_trial_rag.blinded_role_guard import BlindedRoleGuardService
from clinical_trial_rag.protocol_amend_vault import ProtocolAmendVaultService

from .contracts import CitationDeliveryCheck, DeliveryGateReport, QuarantinedCitation

if TYPE_CHECKING:  # pragma: no cover - typing only
    from clinical_trial_rag.evidence_brief_builder import EvidenceBrief

REASON_TEXT: dict[str, str] = {
    "AUTHORIZED": "交付前权限复核通过",
    "SITE_NOT_AUTHORIZED_FOR_PROTOCOL": "研究中心已不在该方案的授权中心列表中",
    "NO_SITE_ROLE_GRANT": "当前未查询到该中心与用户的有效角色授权",
    "GRANT_ACTIVE": "授权有效",
    "GRANT_REVOKED": "角色授权在检索后被撤销",
    "GRANT_SUSPENDED": "角色授权在检索后被暂停",
    "CLAUSE_OUTSIDE_SITE_SCOPE": "条款的中心适用范围已不再包含本中心",
    "BLINDED_TIER_DENIED": "当前角色密级在检索后被收回，不再覆盖该条款密级",
    "CLAUSE_NOT_IN_EFFECTIVE_SNAPSHOT": "该条款已不在所查时刻的生效修订快照中",
}

SAFE_REVOKED_SUMMARY = (
    "交付前权限复核发现部分引用条款的访问授权在检索之后发生变更，"
    "已从本次答复中移除无权查看的条款与结论；请在授权恢复或角色调整后重新提问核对。"
)

DELIVERY_REVOKED_DECISION_CODE = "DELIVERY_AUTHORIZATION_REVOKED"


class AnswerDeliveryGateService:
    """Re-checks payload clauses against live ACL state at the delivery boundary."""

    def __init__(
        self,
        role_guard: BlindedRoleGuardService,
        amend_vault: ProtocolAmendVaultService,
    ) -> None:
        self.role_guard = role_guard
        self.amend_vault = amend_vault

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def verify(
        self,
        *,
        session_id: str,
        turn_no: int,
        protocol_id: str,
        site_id: str,
        user_id: str,
        as_of_utc: str,
        acl_digest_before: str,
        evidence_refs: Sequence[Any],
    ) -> DeliveryGateReport:
        """Re-evaluate every unique ``(amendment_id, clause_id)`` evidence ref."""
        snapshot = self.amend_vault.get_effective_snapshot(protocol_id, as_of_utc)
        clause_by_key: dict[tuple[str, str], Any] = {
            (clause.amendment_id, clause.clause_id): clause for clause in snapshot.clauses
        }
        clause_by_id: dict[str, Any] = {clause.clause_id: clause for clause in snapshot.clauses}

        unique_refs: dict[tuple[str, str], Any] = {}
        for ref in evidence_refs:
            key = (str(ref.amendment_id), str(ref.clause_id))
            unique_refs.setdefault(key, ref)

        acl_digest_after = self.role_guard.compute_acl_digest(
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
        )

        checks: list[CitationDeliveryCheck] = []
        quarantined: list[QuarantinedCitation] = []
        for (amendment_id, clause_id), ref in sorted(unique_refs.items()):
            tier = str(getattr(ref, "blinded_tier", "PUBLIC_PROTOCOL"))
            clause = clause_by_key.get((amendment_id, clause_id)) or clause_by_id.get(clause_id)
            if clause is None:
                check = CitationDeliveryCheck(
                    protocol_id=protocol_id,
                    amendment_id=amendment_id,
                    clause_id=clause_id,
                    blinded_tier=tier,
                    allowed=False,
                    reason_code="CLAUSE_NOT_IN_EFFECTIVE_SNAPSHOT",
                    grant_version=None,
                    acl_digest=acl_digest_after,
                )
            else:
                access = self.role_guard.evaluate_clause_access(
                    protocol_id=protocol_id,
                    site_id=site_id,
                    user_id=user_id,
                    required_tier=clause.blinded_tier,
                    clause_site_scope=clause.site_scope,
                )
                check = CitationDeliveryCheck(
                    protocol_id=protocol_id,
                    amendment_id=clause.amendment_id,
                    clause_id=clause.clause_id,
                    blinded_tier=clause.blinded_tier,
                    allowed=access.allowed,
                    reason_code=access.reason_code,
                    grant_version=access.grant_version,
                    acl_digest=access.acl_digest or acl_digest_after,
                )
            checks.append(check)
            if not check.allowed:
                reason = REASON_TEXT.get(check.reason_code, f"交付前权限复核未通过（{check.reason_code}）")
                quarantined.append(
                    QuarantinedCitation(
                        protocol_id=protocol_id,
                        amendment_id=check.amendment_id,
                        clause_id=check.clause_id,
                        blinded_tier=check.blinded_tier,
                        reason_code=check.reason_code,
                        reason=reason,
                    )
                )

        return DeliveryGateReport(
            session_id=session_id,
            turn_no=turn_no,
            checked_at_utc=self._utc_now_iso(),
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
            acl_digest_before=acl_digest_before or acl_digest_after,
            acl_digest_after=acl_digest_after,
            acl_changed=acl_digest_before != acl_digest_after,
            checks=tuple(checks),
            quarantined=tuple(quarantined),
        )

    def sanitize_brief(
        self,
        brief: "EvidenceBrief",
        report: DeliveryGateReport,
    ) -> "EvidenceBrief":
        """Return a brief with quarantined citations/text stripped.

        The original brief is returned unchanged when the gate quarantines
        nothing.  When all citations are removed the brief becomes an explicit
        delivery-time authorization refusal so the ledger never records a
        conclusion backed by clauses the user can no longer view.
        """
        if not report.quarantined or not brief.citations:
            return brief

        allowed_keys = report.allowed_keys
        kept = tuple(
            citation
            for citation in brief.citations
            if (citation.amendment_id, citation.clause_id) in allowed_keys
        )
        if len(kept) == len(brief.citations):
            return brief

        if not kept:
            return replace(
                brief,
                refused=True,
                decision_code=DELIVERY_REVOKED_DECISION_CODE,
                answer_summary=SAFE_REVOKED_SUMMARY,
                raw_confidence=0.0,
                calibrated_confidence=0.0,
                citations=(),
                acl_digest=report.acl_digest_after,
            )

        lines: list[str] = []
        if brief.expired_notice:
            expired_ids = ", ".join(
                f"{item['clause_id']}@{item['amendment_id']}" for item in brief.expired_notice
            )
            lines.append(
                f"[伦理修订/授权变更提醒] 已作废旧引用（{expired_ids}）"
                f"并基于 {brief.active_amendment_id} 重新检索；交付前权限复核已移除变更后无权查看的条款。"
            )
        for citation in kept:
            lines.append(
                f"[{citation.clause_id}@{citation.amendment_id}|{citation.blinded_tier}] "
                f"{citation.title}：{citation.excerpt}"
            )
        return replace(
            brief,
            citations=kept,
            answer_summary="\n".join(lines),
            acl_digest=report.acl_digest_after,
        )
