from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from clinical_trial_rag.evidence_brief_builder import CitationItem, EvidenceBrief
from clinical_trial_rag.eligibility_retriever import RetrievalOutcome
from clinical_trial_rag.screening_item_planner import (
    ItemEvaluation,
    ItemStatus,
    ReleaseDecision,
    ScreeningItemPlannerService,
    ThresholdFact,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

AMD2_INC02 = (
    "筛选期血清肌酐 ≤1.5×ULN 或 Cockcroft-Gault 公式估算肌酐清除率 eGFR ≥60 mL/min；"
    "总胆红素 ≤1.5×ULN（≤25.6 μmol/L），ALT/AST ≤2.5×ULN。"
)
AMD3_INC02 = (
    "筛选期肌酐清除率 eGFR 下限调整为 ≥50 mL/min（允许 CKD-EPI 公式复核）；"
    "总胆红素 ≤1.5×ULN（≤25.6 μmol/L），无肝转移者 ALT/AST ≤2.5×ULN。"
)


def _citation(clause_id: str, amendment_id: str, text: str, tier: str = "SITE_BLINDED",
              title: str = "肾功能与肝功能实验室基线阈值") -> CitationItem:
    return CitationItem(
        protocol_id="ONCO-2026-III",
        amendment_id=amendment_id,
        clause_id=clause_id,
        section="入选标准",
        blinded_tier=tier,
        title=title,
        excerpt=text,
        text_sha256=f"sha-{clause_id}-{amendment_id}",
        bm25_score=3.0,
    )


def _grounded_brief(citation: CitationItem, confidence: float = 0.8) -> EvidenceBrief:
    return EvidenceBrief(
        session_id="SES-PLAN",
        turn_no=1,
        protocol_id=citation.protocol_id,
        site_id="SITE-BJ-01",
        user_id="crc_lin_01",
        as_of_utc="2026-11-16T00:00:00Z",
        active_amendment_id=citation.amendment_id,
        revision_digest="rev",
        acl_digest="acl",
        refused=False,
        decision_code="GROUNDED_BRIEF_READY",
        answer_summary="grounded",
        raw_confidence=0.9,
        calibrated_confidence=confidence,
        temperature_used=1.65,
        ood_energy=-2.0,
        citations=(citation,),
        cache_key="ck",
    )


def _ok_outcome() -> RetrievalOutcome:
    return RetrievalOutcome(
        protocol_id="ONCO-2026-III",
        site_id="SITE-BJ-01",
        user_id="crc_lin_01",
        as_of_utc="2026-11-16T00:00:00Z",
        active_amendment_id="AMD-3.0",
        revision_digest="rev",
        acl_digest="acl",
        status_code="OK",
        total_candidate_clauses=4,
        authorized_clause_count=4,
        denied_clause_count=0,
        denied_reasons={},
        excluded_future_amendments=(),
        hits=(),
    )


class TestScreeningItemPlannerDecomposition(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = ScreeningItemPlannerService()

    def test_flagship_sentence_splits_into_two_check_items_with_raw_offsets(self) -> None:
        query = "ONCO-2026-III 入组时肾功能 eGFR 和总胆红素（μmol/L）的筛选阈值是多少？"
        planned = self.planner.plan(query, resolved=SimpleNamespace(rewritten_query=query))
        self.assertEqual([item.cluster_key for item in planned], ["egfr", "total_bilirubin"])
        self.assertEqual([item.order for item in planned], [1, 2])
        for item in planned:
            anchor = item.anchor
            self.assertIsNotNone(anchor)
            self.assertEqual(query[anchor["start"]:anchor["end"]], anchor["raw_text"])
        renal = planned[0]
        self.assertIn("eGFR", renal.sub_query)
        self.assertIn("肾功能", renal.sub_query)
        bili = planned[1]
        self.assertEqual(bili.anchor["raw_text"], "总胆红素")

    def test_enumerated_three_metrics_produces_three_items(self) -> None:
        query = "eGFR、总胆红素和 ALT/AST 分别是多少？"
        planned = self.planner.plan(query)
        self.assertEqual([item.cluster_key for item in planned], ["egfr", "total_bilirubin", "alt_ast"])

    def test_related_facets_stay_in_one_item_when_clause_distance_is_long(self) -> None:
        query = "如果受试者存在无症状脑转移，上述方案的排除标准允许放疗稳定后入组吗？"
        planned = self.planner.plan(query)
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0].cluster_key, "brain_metastasis")
        self.assertTrue(
            "放疗" in planned[0].alias_patterns or "放疗" in planned[0].sub_query
        )

    def test_prerequisite_concept_does_not_become_its_own_item(self) -> None:
        query = "无肝转移的患者 ALT/AST 阈值是多少？"
        planned = self.planner.plan(query)
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0].cluster_key, "alt_ast")

    def test_pronoun_only_followup_falls_back_to_coref_rewritten_query(self) -> None:
        query = "请复核这项指标在最新伦理修订后的阈值。"
        rewritten = f"{query} [指代消解上下文: eGFR ; 肾功能 eGFR]"
        planned = self.planner.plan(query, resolved=SimpleNamespace(rewritten_query=rewritten))
        self.assertEqual(len(planned), 1)
        self.assertTrue(planned[0].fallback)
        self.assertIn("eGFR", planned[0].sub_query)


class TestPrerequisiteReleaseDecision(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = ScreeningItemPlannerService()

    def _build_alt_item(self, raw_query: str, clause_text: str, amendment: str = "AMD-3.0"):
        planned = self.planner.plan(raw_query)[0]
        citation = _citation("INC-02", amendment, clause_text)
        evaluation = ItemEvaluation(planned=planned, brief=_grounded_brief(citation), outcome=_ok_outcome())
        return self.planner.build_item(evaluation, raw_query=raw_query)

    def test_conditional_alt_ast_limit_without_liver_status_is_held_with_reason(self) -> None:
        item = self._build_alt_item("ALT/AST 阈值是多少？", AMD3_INC02)
        self.assertEqual(item.status, ItemStatus.HELD_MISSING_PREREQUISITE)
        self.assertEqual(item.release_decision, ReleaseDecision.HOLD)
        self.assertEqual(item.reason_code, "MISSING_APPLICABILITY_PREREQUISITE")
        self.assertEqual(len(item.missing_prerequisites), 1)
        prereq = item.missing_prerequisites[0]
        self.assertEqual(prereq.code, "LIVER_METASTASIS_STATUS")
        self.assertIsNone(prereq.asserted_polarity)
        self.assertIn("肝转移", prereq.question)
        # The service must not release the guarded limit as its own conclusion.
        self.assertEqual(item.conclusion, "")
        self.assertEqual(item.threshold_facts, ())
        self.assertFalse(item.checklist["checkable"])
        # The authorized conditional evidence is still returned for the CRC.
        self.assertEqual([c["clause_id"] for c in item.citations], ["INC-02"])

    def test_alt_ast_limit_is_released_when_absence_of_liver_metastasis_is_stated(self) -> None:
        item = self._build_alt_item("无肝转移的患者 ALT/AST 阈值是多少？", AMD3_INC02)
        self.assertEqual(item.status, ItemStatus.READY)
        self.assertEqual(item.release_decision, ReleaseDecision.RELEASE_NOW)
        self.assertTrue(item.checklist["checkable"])
        self.assertIn("≤2.5×ULN", item.conclusion)
        self.assertTrue(item.confirmed_prerequisites)

    def test_contradictory_liver_status_holds_as_condition_not_met(self) -> None:
        item = self._build_alt_item("有肝转移的患者 ALT/AST 怎么限值？", AMD3_INC02)
        self.assertEqual(item.status, ItemStatus.HELD_PREREQUISITE_CONDITION_NOT_MET)
        self.assertEqual(item.reason_code, "PREREQUISITE_CONDITION_NOT_MET")
        self.assertEqual(item.missing_prerequisites[0].asserted_polarity, "PRESENT")
        self.assertEqual(item.conclusion, "")

    def test_unconditional_alt_ast_limit_in_amd2_is_released(self) -> None:
        item = self._build_alt_item("ALT/AST 阈值是多少？", AMD2_INC02, amendment="AMD-2.0")
        self.assertEqual(item.status, ItemStatus.READY)
        self.assertIn("ALT/AST ≤2.5×ULN", item.conclusion)
        self.assertEqual(item.missing_prerequisites, ())

    def test_threshold_facts_are_attributed_to_nearest_metric(self) -> None:
        query = "肾功能 eGFR 和血清肌酐阈值是多少？"
        planned = self.planner.plan(query)[0]  # renal family merges
        citation = _citation("INC-02", "AMD-2.0", AMD2_INC02)
        evaluation = ItemEvaluation(planned=planned, brief=_grounded_brief(citation), outcome=_ok_outcome())
        item = self.planner.build_item(evaluation, raw_query=query)
        metrics = {(fact.metric, fact.operator, fact.value, fact.unit) for fact in item.threshold_facts}
        self.assertIn(("血清肌酐", "≤", "1.5", "×ULN"), metrics)
        self.assertIn(("eGFR", "≥", "60", "mL/min"), metrics)


class TestDeliveryGateApplication(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = ScreeningItemPlannerService()

    def _ready_answer(self):
        query = "eGFR 阈值是多少？"
        planned = self.planner.plan(query)[0]
        citation = _citation("INC-02", "AMD-3.0", AMD3_INC02)
        evaluation = ItemEvaluation(planned=planned, brief=_grounded_brief(citation), outcome=_ok_outcome())
        item = self.planner.build_item(evaluation, raw_query=query)
        return self.planner.finalize_answer("SES-GATE-UNIT", 1, [item])

    def test_all_citations_quarantined_downgrades_item_and_strips_conclusion(self) -> None:
        answer = self._ready_answer()
        self.assertEqual(answer.release_mode, "ALL_ITEMS_RELEASED")
        quarantined = {("AMD-3.0", "INC-02"): {"reason_code": "GRANT_REVOKED", "reason": "角色授权在检索后被撤销"}}
        updated = self.planner.apply_delivery_gate(answer, frozenset(), quarantined)
        self.assertEqual(updated.release_mode, "ALL_ITEMS_HELD_PENDING")
        item = updated.items[0]
        self.assertEqual(item.status, ItemStatus.HELD_ACCESS_REVOKED)
        self.assertEqual(item.release_decision, ReleaseDecision.HOLD)
        self.assertEqual(item.citations, ())
        self.assertEqual(item.conclusion, "")
        self.assertEqual(item.threshold_facts, ())
        self.assertEqual(item.reason_code, "ACL_REVOKED_OR_DOWNGRADED_BEFORE_DELIVERY")
        self.assertIn("GRANT_REVOKED", item.reason)

    def test_allowed_citations_leave_answer_untouched(self) -> None:
        answer = self._ready_answer()
        allowed = frozenset({("AMD-3.0", "INC-02")})
        updated = self.planner.apply_delivery_gate(answer, allowed, {})
        self.assertEqual(updated.items[0].status, ItemStatus.READY)
        self.assertEqual(len(updated.items[0].citations), 1)

    def test_partial_quarantine_regrounds_from_surviving_citation(self) -> None:
        from dataclasses import replace

        answer = self._ready_answer()
        item = answer.items[0]
        quarantined_cit = _citation("INC-02", "AMD-3.0", AMD3_INC02).to_dict()
        survivor = _citation(
            "INC-03", "AMD-3.0", "eGFR 复核请以 CKD-EPI 公式结果为准并记录筛选日期。",
            title="肾功能复核说明",
        ).to_dict()
        old_fact = ThresholdFact(
            metric="eGFR", operator="≥", value="50", unit="mL/min",
            raw_phrase="eGFR ≥50 mL/min", clause_id="INC-02", amendment_id="AMD-3.0",
        )
        item = replace(
            item,
            citations=(quarantined_cit, survivor),
            threshold_facts=(old_fact,),
            conclusion="eGFR ≥50 mL/min",
        )
        answer = self.planner.finalize_answer("SES-GATE-UNIT", 1, [item])

        allowed = frozenset({("AMD-3.0", "INC-03")})
        quarantine = {("AMD-3.0", "INC-02"): {"reason_code": "GRANT_REVOKED", "reason": "角色授权在检索后被撤销"}}
        updated = self.planner.apply_delivery_gate(answer, allowed, quarantine)
        new_item = updated.items[0]
        self.assertEqual([c["clause_id"] for c in new_item.citations], ["INC-03"])
        self.assertEqual(new_item.status, ItemStatus.READY)
        # Conclusion is rebuilt from the surviving clause, not the quarantined one.
        self.assertNotIn("≥50", new_item.conclusion)
        self.assertIn("CKD-EPI", new_item.conclusion)

    def test_partial_quarantine_without_grounding_survivor_downgrades(self) -> None:
        from dataclasses import replace

        answer = self._ready_answer()
        item = answer.items[0]
        quarantined_cit = _citation("INC-02", "AMD-3.0", AMD3_INC02).to_dict()
        survivor = _citation("INC-04", "AMD-3.0", "本条款仅说明表格填写规范。", title="填表说明").to_dict()
        item = replace(item, citations=(quarantined_cit, survivor), conclusion="旧限值结论")
        answer = self.planner.finalize_answer("SES-GATE-UNIT", 1, [item])

        allowed = frozenset({("AMD-3.0", "INC-04")})
        quarantine = {("AMD-3.0", "INC-02"): {"reason_code": "BLINDED_TIER_DENIED", "reason": "密级收回"}}
        updated = self.planner.apply_delivery_gate(answer, allowed, quarantine)
        new_item = updated.items[0]
        self.assertEqual(new_item.status, ItemStatus.HELD_ACCESS_REVOKED)
        self.assertEqual(new_item.release_decision, ReleaseDecision.HOLD)
        self.assertEqual(new_item.conclusion, "")


if __name__ == "__main__":
    unittest.main()
