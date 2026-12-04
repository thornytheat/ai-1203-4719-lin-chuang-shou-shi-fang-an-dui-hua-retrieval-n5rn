from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinical_trial_rag.answer_delivery_gate import AnswerDeliveryGateService
from clinical_trial_rag.blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    GrantUpdateRequest,
)
from clinical_trial_rag.config import load_runtime_config
from clinical_trial_rag.evidence_brief_builder import CitationItem, EvidenceBrief
from clinical_trial_rag.pipeline import ClinicalTrialRagPipeline
from clinical_trial_rag.protocol_amend_vault import ProtocolAmendVaultService

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


def _citation(clause_id: str = "INC-02", amendment_id: str = "AMD-3.0",
              tier: str = "SITE_BLINDED", text: str = "eGFR ≥50 mL/min。") -> CitationItem:
    return CitationItem(
        protocol_id="ONCO-2026-III",
        amendment_id=amendment_id,
        clause_id=clause_id,
        section="入选标准",
        blinded_tier=tier,
        title="肾功能阈值",
        excerpt=text,
        text_sha256=f"sha-{clause_id}",
        bm25_score=3.0,
    )


def _brief(citations: tuple[CitationItem, ...], acl_digest: str = "acl-before") -> EvidenceBrief:
    return EvidenceBrief(
        session_id="SES-GATE",
        turn_no=1,
        protocol_id="ONCO-2026-III",
        site_id="SITE-BJ-01",
        user_id="crc_lin_01",
        as_of_utc="2026-11-16T00:00:00Z",
        active_amendment_id="AMD-3.0",
        revision_digest="rev",
        acl_digest=acl_digest,
        refused=False,
        decision_code="GROUNDED_BRIEF_READY",
        answer_summary="\n".join(f"[{c.clause_id}] {c.excerpt}" for c in citations),
        raw_confidence=0.9,
        calibrated_confidence=0.8,
        temperature_used=1.65,
        ood_energy=-2.0,
        citations=citations,
    )


class TestAnswerDeliveryGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.pipeline.load_sample_directory(SAMPLE_DIR)
        self.gate = self.pipeline.delivery_gate
        self.role_guard = self.pipeline.role_guard

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_authorized_citations_pass_and_digest_stable(self) -> None:
        before_digest = self.role_guard.compute_acl_digest(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01"
        )
        report = self.gate.verify(
            session_id="SES-GATE", turn_no=1,
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01",
            as_of_utc="2026-11-16T00:00:00Z", acl_digest_before=before_digest,
            evidence_refs=[_citation()],
        )
        self.assertEqual(len(report.checks), 1)
        self.assertTrue(report.checks[0].allowed)
        self.assertEqual(report.checks[0].reason_code, "AUTHORIZED")
        self.assertEqual(report.quarantined, ())
        self.assertFalse(report.acl_changed)
        self.assertEqual(report.allowed_keys, {("AMD-3.0", "INC-02")})

    def test_concurrent_revocation_quarantines_clause_and_changes_digest(self) -> None:
        grant = self.role_guard.get_grant("GR-BJ01-CRC-01")
        self.assertIsNotNone(grant)
        before_digest = self.role_guard.compute_acl_digest(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01"
        )
        self.role_guard.revoke_grant("GR-BJ01-CRC-01", expected_version=grant.version)

        report = self.gate.verify(
            session_id="SES-GATE", turn_no=1,
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01",
            as_of_utc="2026-11-16T00:00:00Z", acl_digest_before=before_digest,
            evidence_refs=[_citation()],
        )
        self.assertTrue(report.acl_changed)
        self.assertNotEqual(report.acl_digest_before, report.acl_digest_after)
        self.assertEqual(len(report.quarantined), 1)
        self.assertEqual(report.quarantined[0].clause_id, "INC-02")
        self.assertEqual(report.quarantined[0].reason_code, "GRANT_REVOKED")
        self.assertEqual(report.allowed_keys, frozenset())

    def test_tier_downgrade_quarantines_site_blinded_clause(self) -> None:
        grant = self.role_guard.get_grant("GR-BJ01-CRC-01")
        self.role_guard.update_grant_optimistic(
            GrantUpdateRequest(
                grant_id="GR-BJ01-CRC-01",
                expected_version=grant.version,
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL,),
            )
        )
        report = self.gate.verify(
            session_id="SES-GATE", turn_no=1,
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01",
            as_of_utc="2026-11-16T00:00:00Z", acl_digest_before="old",
            evidence_refs=[_citation(tier="SITE_BLINDED")],
        )
        self.assertEqual(report.quarantined[0].reason_code, "BLINDED_TIER_DENIED")

    def test_revocation_blocks_even_public_tier_clauses(self) -> None:
        # crc_lin loses everything via revocation; a PUBLIC clause is also gated
        # by grant status (ACTIVE required), so it is quarantined too.
        grant = self.role_guard.get_grant("GR-BJ01-CRC-01")
        self.role_guard.revoke_grant("GR-BJ01-CRC-01", expected_version=grant.version)
        report = self.gate.verify(
            session_id="SES-GATE", turn_no=1,
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01",
            as_of_utc="2026-11-16T00:00:00Z", acl_digest_before="old",
            evidence_refs=[_citation("INC-01", "AMD-3.0", "年龄 18～80 岁。", "PUBLIC_PROTOCOL")],
        )
        self.assertFalse(report.checks[0].allowed)
        self.assertEqual(report.quarantined[0].reason_code, "GRANT_REVOKED")

    def test_sanitize_brief_strips_revoked_citations_and_text(self) -> None:
        grant = self.role_guard.get_grant("GR-BJ01-CRC-01")
        self.role_guard.revoke_grant("GR-BJ01-CRC-01", expected_version=grant.version)
        citation = _citation()
        brief = _brief((citation,), acl_digest="acl-before")
        report = self.gate.verify(
            session_id="SES-GATE", turn_no=1,
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01",
            as_of_utc="2026-11-16T00:00:00Z", acl_digest_before="acl-before",
            evidence_refs=[citation],
        )
        sanitized = self.gate.sanitize_brief(brief, report)
        self.assertTrue(sanitized.refused)
        self.assertEqual(sanitized.decision_code, "DELIVERY_AUTHORIZATION_REVOKED")
        self.assertEqual(sanitized.citations, ())
        self.assertNotIn("≥50", sanitized.answer_summary)
        self.assertEqual(sanitized.acl_digest, report.acl_digest_after)

    def test_sanitize_brief_keeps_still_allowed_citations(self) -> None:
        public_citation = _citation("INC-01", "AMD-3.0", "年龄 18～80 岁。", "PUBLIC_PROTOCOL")
        brief = _brief((public_citation,))
        report = self.gate.verify(
            session_id="SES-GATE", turn_no=1,
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01",
            as_of_utc="2026-11-16T00:00:00Z", acl_digest_before="",
            evidence_refs=[public_citation],
        )
        sanitized = self.gate.sanitize_brief(brief, report)
        self.assertFalse(sanitized.refused)
        self.assertEqual(len(sanitized.citations), 1)
        self.assertIn("INC-01", sanitized.answer_summary)


if __name__ == "__main__":
    unittest.main()
