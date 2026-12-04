from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .answer_delivery_gate import AnswerDeliveryGateService
from .blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    GrantUpdateRequest,
    RoleGrant,
    StaleGrantVersionError,
)
from .citation_expiry_check import CitationExpiryCheckService
from .config import RuntimeConfig
from .crc_query_ledger import CrcQueryLedgerService, LedgerExportSummary, LedgerPersistenceError
from .dialog_coref_tracker import DialogCorefTrackerService
from .dialog_coref_tracker.contracts import ResolvedDialogQuery
from .eligibility_retriever import EligibilityRetrieverService
from .evidence_brief_builder import CitationItem, EvidenceBriefBuilderService
from .protocol_amend_vault import ProtocolAmendVaultService, normalize_to_utc
from .screening_item_planner import ItemEvaluation, ScreeningItemPlannerService


class ClinicalTrialRagPipeline:
    """End-to-end orchestrator wiring the seven domain modules in strict DAG order."""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        db_path = self.config.db_path
        self.role_guard = BlindedRoleGuardService(db_path=db_path)
        self.amend_vault = ProtocolAmendVaultService(db_path=db_path)
        self.coref_tracker = DialogCorefTrackerService(max_history_turns=config.max_history_turns)
        self.retriever = EligibilityRetrieverService(
            role_guard=self.role_guard,
            amend_vault=self.amend_vault,
            policy=config.retrieval_policy,
        )
        self.expiry_checker = CitationExpiryCheckService(
            role_guard=self.role_guard,
            amend_vault=self.amend_vault,
            code_version=config.code_version,
        )
        self.brief_builder = EvidenceBriefBuilderService(policy=config.calibration_policy)
        self.ledger = CrcQueryLedgerService(db_path=db_path)
        self.item_planner = ScreeningItemPlannerService()
        self.delivery_gate = AnswerDeliveryGateService(
            role_guard=self.role_guard,
            amend_vault=self.amend_vault,
        )
        # Serialize turns within one session so turn numbering and the
        # resolve->persist->commit/rollback lifecycle stay deterministic under
        # the threaded HTTP server.  Different sessions remain fully concurrent.
        self._session_locks: dict[str, threading.Lock] = {}
        self._session_locks_guard = threading.Lock()
        # Test/ops seam: invoked immediately before the delivery ACL recheck.
        # A handler can use it to inject a concurrent grant revocation and prove
        # the gate strips clauses that lost authorization mid-flight.
        self.pre_delivery_gate_hook: Callable[[], None] | None = None

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._session_locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def load_sample_directory(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        grants_file = base / "site_blinded_grants.json"
        amendments_file = base / "protocol_amendments.json"
        if not grants_file.is_file() or not amendments_file.is_file():
            raise ValueError(f"Sample data files missing in {base}")
        with grants_file.open("r", encoding="utf-8") as handle:
            grants_payload = json.load(handle)
        with amendments_file.open("r", encoding="utf-8") as handle:
            amend_payload = json.load(handle)
        grant_stats = self.role_guard.load_seed_payload(grants_payload)
        amend_count = self.amend_vault.load_seed_payload(amend_payload)
        integrity = self.role_guard.audit_bidirectional_references()
        return {
            "protocols_loaded": grant_stats["protocols_loaded"],
            "grants_loaded": grant_stats["grants_loaded"],
            "amendments_loaded": amend_count,
            "referential_integrity": integrity.to_dict(),
        }

    def _build_itemized_answer(
        self,
        *,
        session_id: str,
        turn_no: int,
        raw_query: str,
        resolved: Any,
        protocol_id: str,
        site_id: str,
        user_id: str,
        as_of_utc: str,
        expiry_report: Any,
    ) -> tuple[Any, list[ItemEvaluation]]:
        """Decompose the utterance and evaluate every screening item independently."""
        planned_items = self.item_planner.plan(raw_query, resolved)
        # Per-item briefs must not re-attach the turn-level expired-citation notice;
        # the aggregate brief owns the session expiry narrative.
        item_expiry = replace(
            expiry_report,
            expired_citations=(),
            invalidation_reasons=(),
            cache_hit=False,
        )
        evaluations: list[ItemEvaluation] = []
        for planned in planned_items:
            sub_resolved = ResolvedDialogQuery(
                session_id=session_id,
                turn_no=turn_no,
                raw_query=planned.sub_query,
                rewritten_query=planned.sub_query,
                token_spans=(),
                mentions=(),
                resolutions=(),
                active_context_terms=(),
            )
            item_outcome = self.retriever.retrieve(
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                as_of_timestamp=as_of_utc,
                resolved_query=sub_resolved,
            )
            item_brief = self.brief_builder.build_brief(
                session_id=session_id,
                turn_no=turn_no,
                raw_query=planned.sub_query,
                outcome=item_outcome,
                expiry_report=item_expiry,
            )
            evaluations.append(
                ItemEvaluation(planned=planned, brief=item_brief, outcome=item_outcome)
            )

        items = [
            self.item_planner.build_item(evaluation, raw_query=raw_query)
            for evaluation in evaluations
        ]
        notes: list[str] = []
        if len(planned_items) > 1:
            notes.append(
                f"依据顿号/并列连接与指标锚点把一句话拆为 {len(planned_items)} 个筛选分项，"
                "各分项独立检索、校准与前提核验；可核实项先行交付，需补前提的分项随答复暂缓并给出理由。"
            )
        if any(planned.fallback for planned in planned_items):
            notes.append("存在未命中独立指标锚点的分项，已使用多轮指代消解改写后的整句进行检索。")
        answer = self.item_planner.finalize_answer(
            session_id=session_id,
            turn_no=turn_no,
            items=items,
            planning_notes=notes,
        )
        return answer, evaluations

    @staticmethod
    def _citation_refs_from_dicts(citation_dicts: Any) -> tuple[CitationItem, ...]:
        refs: list[CitationItem] = []
        for citation in citation_dicts:
            if isinstance(citation, CitationItem):
                refs.append(citation)
                continue
            try:
                refs.append(CitationItem(**dict(citation)))
            except TypeError:
                continue
        return tuple(refs)

    def ask_turn(
        self,
        session_id: str,
        protocol_id: str,
        site_id: str,
        user_id: str,
        query: str,
        asked_at: str,
        itemize: bool = True,
    ) -> dict[str, Any]:
        as_of_utc, _ = normalize_to_utc(asked_at)
        with self._session_lock(session_id):
            # resolve_turn reserves the next turn number and records a draft in
            # dialog history.  It is committed implicitly only after the receipt
            # is durable; on terminal ledger failure discard_turn rewinds it.
            resolved = self.coref_tracker.resolve_turn(
                session_id=session_id,
                raw_query=query,
                asked_at_utc=as_of_utc,
                default_protocol_id=protocol_id,
            )
            try:
                expiry_report, cached_outcome = self.expiry_checker.inspect_and_lookup_cache(
                    session_id=session_id,
                    protocol_id=protocol_id,
                    site_id=site_id,
                    user_id=user_id,
                    as_of_timestamp=as_of_utc,
                    rewritten_query=resolved.rewritten_query,
                    config_hash=self.config.config_hash,
                )
                if cached_outcome is not None:
                    outcome = cached_outcome
                else:
                    outcome = self.retriever.retrieve(
                        protocol_id=protocol_id,
                        site_id=site_id,
                        user_id=user_id,
                        as_of_timestamp=as_of_utc,
                        resolved_query=resolved,
                    )
                    self.expiry_checker.record_retrieval_and_pins(
                        session_id=session_id,
                        turn_no=resolved.turn_no,
                        rewritten_query=resolved.rewritten_query,
                        config_hash=self.config.config_hash,
                        outcome=outcome,
                    )

                brief = self.brief_builder.build_brief(
                    session_id=session_id,
                    turn_no=resolved.turn_no,
                    raw_query=query,
                    outcome=outcome,
                    expiry_report=expiry_report,
                )

                itemized_answer = None
                evaluations: list[ItemEvaluation] = []
                if itemize:
                    itemized_answer, evaluations = self._build_itemized_answer(
                        session_id=session_id,
                        turn_no=resolved.turn_no,
                        raw_query=query,
                        resolved=resolved,
                        protocol_id=protocol_id,
                        site_id=site_id,
                        user_id=user_id,
                        as_of_utc=as_of_utc,
                        expiry_report=expiry_report,
                    )

                # Every clause that can reach the wire must pass the live ACL
                # recheck at the delivery boundary (covers retrieval/revocation
                # concurrency and the aggregate retrieval block too).
                evidence_refs: list[Any] = list(outcome.hits)
                evidence_refs.extend(brief.citations)
                for evaluation in evaluations:
                    evidence_refs.extend(evaluation.brief.citations)

                if self.pre_delivery_gate_hook is not None:
                    self.pre_delivery_gate_hook()

                gate_report = self.delivery_gate.verify(
                    session_id=session_id,
                    turn_no=resolved.turn_no,
                    protocol_id=protocol_id,
                    site_id=site_id,
                    user_id=user_id,
                    as_of_utc=as_of_utc,
                    acl_digest_before=outcome.acl_digest,
                    evidence_refs=evidence_refs,
                )

                brief = self.delivery_gate.sanitize_brief(brief, gate_report)
                if gate_report.quarantined:
                    allowed_keys = gate_report.allowed_keys
                    safe_outcome = replace(
                        outcome,
                        hits=tuple(
                            hit
                            for hit in outcome.hits
                            if (hit.amendment_id, hit.clause_id) in allowed_keys
                        ),
                        acl_digest=gate_report.acl_digest_after,
                    )
                else:
                    safe_outcome = outcome

                itemized_payload: dict[str, Any] | None = None
                if itemized_answer is not None:
                    itemized_answer = self.item_planner.apply_delivery_gate(
                        itemized_answer,
                        gate_report.allowed_keys,
                        gate_report.quarantine_map,
                    )
                    itemized_payload = itemized_answer.to_dict()
                    # Persist the delivery-boundary decision with the checklist so
                    # the ledger can explain any concurrent-access holds.
                    itemized_payload["delivery_gate"] = gate_report.to_dict()
                    delivered_refs: list[CitationItem] = []
                    for item in itemized_answer.items:
                        delivered_refs.extend(self._citation_refs_from_dicts(item.citations))
                    if delivered_refs:
                        self.expiry_checker.record_citation_pins(
                            session_id=session_id,
                            turn_no=resolved.turn_no,
                            protocol_id=protocol_id,
                            site_id=site_id,
                            user_id=user_id,
                            revision_digest=safe_outcome.revision_digest,
                            acl_digest=safe_outcome.acl_digest,
                            config_hash=self.config.config_hash,
                            citations=delivered_refs,
                        )

                # Durable receipt with bounded retry.  Only a successfully
                # appended receipt lets this draft turn remain in dialog history;
                # the outer handler rewinds the draft on terminal failure.
                receipt, persistence = self.ledger.append_receipt_with_retry(
                    brief=brief,
                    expiry_report=expiry_report,
                    raw_query=query,
                    rewritten_query=resolved.rewritten_query,
                    config_hash=self.config.config_hash,
                    code_version=self.config.code_version,
                    itemized_payload=itemized_payload,
                )

                return {
                    "receipt_id": receipt.receipt_id,
                    "session_id": session_id,
                    "turn_no": resolved.turn_no,
                    "resolved_query": resolved.to_dict(),
                    "expiry_report": expiry_report.to_dict(),
                    "retrieval": safe_outcome.to_dict(),
                    "brief": brief.to_dict(),
                    "itemized": itemized_payload,
                    "itemized_answer": itemized_payload,
                    "items": itemized_payload["items"] if itemized_payload is not None else None,
                    "delivery_gate": gate_report.to_dict(),
                    "ledger_persistence": persistence,
                }
            except LedgerPersistenceError:
                # Retries exhausted: this round was never written.  Rewind the
                # dialog draft and its citation pins so a later follow-up cannot
                # resolve against a turn that has no ledger receipt.
                self.coref_tracker.discard_turn(session_id, resolved.turn_no)
                self.expiry_checker.rollback_turn_pins(session_id, resolved.turn_no)
                raise
            except Exception:
                # Any other failure after reserving the turn must likewise not
                # leave an unpersisted round as the basis for future questions.
                self.coref_tracker.discard_turn(session_id, resolved.turn_no)
                self.expiry_checker.rollback_turn_pins(session_id, resolved.turn_no)
                raise

    def replay_sample_sessions(self, sessions_file: str | Path) -> list[dict[str, Any]]:
        with Path(sessions_file).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        results: list[dict[str, Any]] = []
        for session in payload.get("sessions", []):
            for turn in session.get("turns", []):
                response = self.ask_turn(
                    session_id=str(session["session_id"]),
                    protocol_id=str(session["protocol_id"]),
                    site_id=str(session["site_id"]),
                    user_id=str(session["user_id"]),
                    query=str(turn["query"]),
                    asked_at=str(turn["asked_at"]),
                )
                results.append(response)
        return results

    def run_dirty_audit_suite(self, dirty_file: str | Path) -> dict[str, Any]:
        with Path(dirty_file).open("r", encoding="utf-8") as handle:
            cases = json.load(handle)

        future_case = cases["case_future_amendment_probe"]
        future_res = self.ask_turn(
            session_id=str(future_case["session_id"]),
            protocol_id=str(future_case["protocol_id"]),
            site_id=str(future_case["site_id"]),
            user_id=str(future_case["user_id"]),
            query=str(future_case["query"]),
            asked_at=str(future_case["asked_at"]),
        )

        unblind_case = cases["case_unblinding_privilege_probe"]
        unblind_res = self.ask_turn(
            session_id=str(unblind_case["session_id"]),
            protocol_id=str(unblind_case["protocol_id"]),
            site_id=str(unblind_case["site_id"]),
            user_id=str(unblind_case["user_id"]),
            query=str(unblind_case["query"]),
            asked_at=str(unblind_case["asked_at"]),
        )

        ood_case = cases["case_ood_query"]
        ood_res = self.ask_turn(
            session_id=str(ood_case["session_id"]),
            protocol_id=str(ood_case["protocol_id"]),
            site_id=str(ood_case["site_id"]),
            user_id=str(ood_case["user_id"]),
            query=str(ood_case["query"]),
            asked_at=str(ood_case["asked_at"]),
        )

        denied_case = cases["case_all_denied_query"]
        denied_res = self.ask_turn(
            session_id=str(denied_case["session_id"]),
            protocol_id=str(denied_case["protocol_id"]),
            site_id=str(denied_case["site_id"]),
            user_id=str(denied_case["user_id"]),
            query=str(denied_case["query"]),
            asked_at=str(denied_case["asked_at"]),
        )

        stale_case = cases["case_stale_optimistic_lock"]
        stale_blocked = False
        stale_error = ""
        grant_id = str(stale_case["grant_id"])
        current = self.role_guard.get_grant(grant_id)
        if current is not None:
            self.role_guard.update_grant_optimistic(
                GrantUpdateRequest(
                    grant_id=grant_id,
                    expected_version=current.version,
                    allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL, BlindedTier.SITE_BLINDED),
                )
            )
            try:
                self.role_guard.update_grant_optimistic(
                    GrantUpdateRequest(
                        grant_id=grant_id,
                        expected_version=current.version,
                        status="REVOKED",
                    )
                )
            except StaleGrantVersionError as exc:
                stale_blocked = True
                stale_error = str(exc)

        ref_case = cases["case_unidirectional_ref"]
        self.role_guard.add_protocol_site_link(
            str(ref_case["protocol_id"]),
            str(ref_case["extra_protocol_site"]),
        )
        orphan = ref_case["orphan_grant"]
        self.role_guard.upsert_grant(
            RoleGrant(
                grant_id=str(orphan["grant_id"]),
                site_id=str(orphan["site_id"]),
                protocol_id=str(orphan["protocol_id"]),
                user_id=str(orphan["user_id"]),
                role_name=str(orphan["role_name"]),
                allowed_tiers=tuple(BlindedTier.parse(str(t)) for t in orphan["allowed_tiers"]),
                status=str(orphan["status"]),
                version=int(orphan["version"]),
                updated_at=str(orphan["updated_at"]),
            ),
            allow_overwrite=True,
        )
        ref_report = self.role_guard.audit_bidirectional_references()

        return {
            "future_amendment_probe": {
                "decision_code": future_res["brief"]["decision_code"],
                "excluded_future_amendments": future_res["retrieval"]["excluded_future_amendments"],
                "refused": future_res["brief"]["refused"],
            },
            "unblinding_privilege_probe": {
                "decision_code": unblind_res["brief"]["decision_code"],
                "refused": unblind_res["brief"]["refused"],
            },
            "ood_query": {
                "decision_code": ood_res["brief"]["decision_code"],
                "refused": ood_res["brief"]["refused"],
            },
            "all_denied_query": {
                "decision_code": denied_res["brief"]["decision_code"],
                "retrieval_status": denied_res["retrieval"]["status_code"],
                "denied_clause_count": denied_res["retrieval"]["denied_clause_count"],
            },
            "stale_optimistic_lock": {
                "blocked": stale_blocked,
                "error": stale_error,
            },
            "bidirectional_ref_audit": ref_report.to_dict(),
        }

    def export_ledger(self, output_path: str | Path) -> LedgerExportSummary:
        return self.ledger.export_atomic_json(output_path=output_path)

    def health_summary(self) -> dict[str, Any]:
        integrity = self.role_guard.audit_bidirectional_references()
        ledger_check = self.ledger.verify_ledger_integrity()
        return {
            "status": "ok",
            "service": "clinical_trial_rag",
            "config": self.config.to_summary(),
            "stage_dag": list(self.expiry_checker.stage_order),
            "cache_entries": self.expiry_checker.cache_size(),
            "acl_referential_integrity": integrity.to_dict(),
            "ledger_integrity": ledger_check.to_dict(),
        }
