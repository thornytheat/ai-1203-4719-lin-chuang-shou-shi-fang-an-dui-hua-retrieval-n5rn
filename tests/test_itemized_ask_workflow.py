from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from threading import Event

from clinical_trial_rag.config import load_runtime_config
from clinical_trial_rag.crc_query_ledger import LedgerPersistenceError
from clinical_trial_rag.pipeline import ClinicalTrialRagPipeline
from clinical_trial_rag.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class ItemizedWorkflowTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.pipeline.load_sample_directory(SAMPLE_DIR)

    def tearDown(self) -> None:
        self.pipeline.pre_delivery_gate_hook = None
        self.tmpdir.cleanup()

    def ask(self, session_id: str, query: str, asked_at: str, user_id: str = "crc_lin_01",
            site_id: str = "SITE-BJ-01", protocol_id: str = "ONCO-2026-III") -> dict:
        return self.pipeline.ask_turn(
            session_id=session_id,
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
            query=query,
            asked_at=asked_at,
        )


class TestMultiConditionItemizedAnswer(ItemizedWorkflowTestBase):
    def test_flagship_one_sentence_two_conditions_returns_checkable_items(self) -> None:
        # Exact turn-1 query of the shipped multi-turn sample at AMD-2.0 time.
        response = self.ask(
            "SES-ITEM-FLAG",
            "ONCO-2026-III 入组时肾功能 eGFR 和总胆红素（μmol/L）的筛选阈值是多少？",
            "2026-11-10T14:00:00+08:00",
        )
        itemized = response["itemized"]
        self.assertIsNotNone(itemized)
        self.assertEqual(itemized["schema_version"], "itemized-screening-v1")
        self.assertEqual(itemized["total_items"], 2)
        self.assertEqual(itemized["release_mode"], "ALL_ITEMS_RELEASED")
        self.assertEqual(itemized["released_count"], 2)

        labels = [item["label"] for item in itemized["items"]]
        self.assertTrue(any("肾功能" in label for label in labels))
        self.assertIn("总胆红素", labels)

        renal, bili = itemized["items"]
        self.assertEqual(renal["status"], "READY")
        self.assertEqual(renal["release_decision"], "RELEASE_NOW")
        self.assertTrue(renal["checklist"]["checkable"])
        self.assertIn("eGFR", renal["conclusion"])
        renal_facts = {(f["metric"], f["value"], f["unit"]) for f in renal["threshold_facts"]}
        self.assertIn(("eGFR", "60", "mL/min"), renal_facts)
        self.assertEqual(renal["citations"][0]["clause_id"], "INC-02")
        self.assertEqual(renal["citations"][0]["amendment_id"], "AMD-2.0")

        self.assertEqual(bili["status"], "READY")
        bili_values = " ".join(f"{f['value']}{f['unit']}" for f in bili["threshold_facts"])
        self.assertIn("25.6μmol/L", bili_values.replace(" ", ""))
        self.assertEqual([c["clause_id"] for c in bili["citations"]], ["INC-02"])

        # Top-level convenience alias and persisted itemized ledger payload.
        self.assertEqual(len(response["items"]), 2)
        receipt = self.pipeline.ledger.get_receipt(response["receipt_id"])
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.itemized_payload["release_mode"], "ALL_ITEMS_RELEASED")
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)

    def test_verifiable_items_ship_first_while_prerequisite_item_is_held_with_reason(self) -> None:
        response = self.ask(
            "SES-ITEM-PARTIAL",
            "eGFR、总胆红素和 ALT/AST 分别是多少？",
            "2026-11-16T09:00:00+08:00",  # AMD-3.0 active
        )
        itemized = response["itemized"]
        self.assertEqual(itemized["release_mode"], "PARTIAL_RELEASE_RELEASING_VERIFIABLE_ITEMS")
        self.assertEqual(itemized["released_count"], 2)
        self.assertEqual(itemized["held_count"], 1)

        by_key = {item["subject_key"]: item for item in itemized["items"]}
        egfr = by_key["egfr"]
        bili = by_key["total_bilirubin"]
        alt = by_key["alt_ast"]

        self.assertEqual(egfr["status"], "READY")
        self.assertIn("≥50", egfr["conclusion"])
        self.assertEqual(egfr["citations"][0]["amendment_id"], "AMD-3.0")
        self.assertIn("25.6", bili["conclusion"])

        self.assertEqual(alt["status"], "HELD_MISSING_PREREQUISITE")
        self.assertEqual(alt["release_decision"], "HOLD")
        self.assertEqual(alt["reason_code"], "MISSING_APPLICABILITY_PREREQUISITE")
        self.assertEqual(len(alt["missing_prerequisites"]), 1)
        prereq = alt["missing_prerequisites"][0]
        self.assertEqual(prereq["code"], "LIVER_METASTASIS_STATUS")
        self.assertIn("肝转移", prereq["question"])
        self.assertIn("无肝转移者", prereq["evidence_phrase"])
        # The guarded limit must not be released as the item conclusion.
        self.assertEqual(alt["conclusion"], "")
        self.assertEqual(alt["threshold_facts"], [])
        self.assertFalse(alt["checklist"]["checkable"])
        # Reasons are returned at turn level too.
        self.assertTrue(any("ALT/AST" in line and "暂缓" in line for line in itemized["decision_rationale"]))

    def test_prerequisite_gate_is_version_cut_sensitive(self) -> None:
        # AMD-2.0 ALT/AST limit has no liver-metastasis qualifier -> releasable.
        old = self.ask("SES-ITEM-VER-OLD", "ALT/AST 阈值是多少？", "2026-11-10T09:00:00+08:00")
        old_item = old["itemized"]["items"][0]
        self.assertEqual(old_item["status"], "READY")
        self.assertIn("2.5×ULN", old_item["conclusion"])
        self.assertEqual(old_item["citations"][0]["amendment_id"], "AMD-2.0")

        # Same question after AMD-3.0 introduces the prerequisite -> held.
        new = self.ask("SES-ITEM-VER-NEW", "ALT/AST 阈值是多少？", "2026-11-16T09:00:00+08:00")
        new_item = new["itemized"]["items"][0]
        self.assertEqual(new_item["status"], "HELD_MISSING_PREREQUISITE")
        self.assertEqual(new_item["citations"][0]["amendment_id"], "AMD-3.0")

    def test_prerequisite_assertion_polarity_drives_release_or_hold(self) -> None:
        satisfied = self.ask(
            "SES-ITEM-PREREQ-YES", "无肝转移的患者 ALT/AST 阈值是多少？", "2026-11-16T09:00:00+08:00"
        )
        yes_item = satisfied["itemized"]["items"][0]
        self.assertEqual(yes_item["status"], "READY")
        self.assertTrue(yes_item["confirmed_prerequisites"])
        self.assertIn("2.5×ULN", yes_item["conclusion"])

        contradicted = self.ask(
            "SES-ITEM-PREREQ-NO", "有肝转移的患者 ALT/AST 怎么限值？", "2026-11-16T09:00:00+08:00"
        )
        no_item = contradicted["itemized"]["items"][0]
        self.assertEqual(no_item["status"], "HELD_PREREQUISITE_CONDITION_NOT_MET")
        self.assertEqual(no_item["reason_code"], "PREREQUISITE_CONDITION_NOT_MET")
        self.assertEqual(no_item["missing_prerequisites"][0]["asserted_polarity"], "PRESENT")

    def test_itemize_false_keeps_legacy_response_shape(self) -> None:
        response = self.pipeline.ask_turn(
            session_id="SES-NO-ITEM", protocol_id="ONCO-2026-III", site_id="SITE-BJ-01",
            user_id="crc_lin_01", query="eGFR 筛选阈值是多少？",
            asked_at="2026-11-16T09:00:00+08:00", itemize=False,
        )
        self.assertIsNone(response["itemized"])
        self.assertIsNone(response["items"])
        self.assertEqual(response["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertTrue(response["delivery_gate"]["enforced"])


class TestConcurrentRevocationDeliveryGate(ItemizedWorkflowTestBase):
    def test_revocation_between_retrieval_and_delivery_strips_all_forbidden_clauses(self) -> None:
        def revoke_midflight() -> None:
            grant = self.pipeline.role_guard.get_grant("GR-BJ01-CRC-01")
            assert grant is not None
            self.pipeline.role_guard.revoke_grant("GR-BJ01-CRC-01", expected_version=grant.version)

        self.pipeline.pre_delivery_gate_hook = revoke_midflight
        response = self.ask(
            "SES-CONC-REVOKE",
            "eGFR 和总胆红素的筛选阈值是多少？",
            "2026-11-16T09:00:00+08:00",
        )

        gate = response["delivery_gate"]
        self.assertTrue(gate["acl_changed"])
        self.assertGreaterEqual(gate["quarantined_count"], 1)
        self.assertTrue(all(not check["allowed"] for check in gate["checks"]))
        self.assertTrue(
            any(q["reason_code"] == "GRANT_REVOKED" for q in gate["quarantined"])
        )

        # Aggregate brief and raw retrieval block carry no clause evidence.
        self.assertEqual(response["brief"]["decision_code"], "DELIVERY_AUTHORIZATION_REVOKED")
        self.assertTrue(response["brief"]["refused"])
        self.assertEqual(response["brief"]["citations"], [])
        self.assertEqual(response["retrieval"]["hits"], [])

        # Every item is held with the concurrency reason and no leaked text.
        self.assertEqual(response["itemized"]["release_mode"], "ALL_ITEMS_HELD_PENDING")
        for item in response["itemized"]["items"]:
            self.assertEqual(item["status"], "HELD_ACCESS_REVOKED_DURING_DELIVERY")
            self.assertEqual(item["citations"], [])
            self.assertEqual(item["conclusion"], "")
            self.assertIn("ACL_REVOKED_OR_DOWNGRADED_BEFORE_DELIVERY", item["reason_code"])

        blob = json.dumps(response, ensure_ascii=False)
        for forbidden in ("CKD-EPI", "≥50 mL/min", "25.6", "无肝转移者", "下限调整为"):
            self.assertNotIn(forbidden, blob, f"forbidden clause text leaked: {forbidden}")

        # The persisted receipt records the sanitized delivery and gate outcome.
        receipt = self.pipeline.ledger.get_receipt(response["receipt_id"])
        self.assertEqual(receipt.decision_code, "DELIVERY_AUTHORIZATION_REVOKED")
        self.assertEqual(receipt.citations, ())
        self.assertEqual(
            receipt.itemized_payload["delivery_gate"]["quarantined_count"],
            gate["quarantined_count"],
        )
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)

    def test_real_thread_revocation_races_the_delivery_gate(self) -> None:
        entered = Event()
        proceed = Event()

        def hook() -> None:
            entered.set()
            self.assertTrue(proceed.wait(timeout=10))

        self.pipeline.pre_delivery_gate_hook = hook
        box: dict[str, object] = {}

        def worker() -> None:
            try:
                box["response"] = self.ask(
                    "SES-CONC-THREAD", "eGFR 筛选阈值是多少？", "2026-11-16T09:00:00+08:00"
                )
            except Exception as exc:  # pragma: no cover - failure path reported below
                box["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(timeout=10), "delivery hook was never entered")
        grant = self.pipeline.role_guard.get_grant("GR-BJ01-CRC-01")
        self.assertIsNotNone(grant)
        self.pipeline.role_guard.revoke_grant("GR-BJ01-CRC-01", expected_version=grant.version)
        proceed.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", box, f"ask failed under race: {box.get('error')!r}")

        response = box["response"]
        self.assertGreaterEqual(response["delivery_gate"]["quarantined_count"], 1)
        blob = json.dumps(response, ensure_ascii=False)
        self.assertNotIn("CKD-EPI", blob)
        self.assertEqual(response["brief"]["citations"], [])


class TestLedgerRetryAndTurnLifecycle(ItemizedWorkflowTestBase):
    def test_transient_append_failure_is_retried_and_turn_is_committed_once(self) -> None:
        original_append = self.pipeline.ledger.append_receipt
        calls = {"n": 0}

        def flaky_append(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return original_append(*args, **kwargs)

        self.pipeline.ledger.append_receipt = flaky_append  # type: ignore[assignment]
        response = self.ask("SES-RETRY-OK", "eGFR 筛选阈值是多少？", "2026-11-16T09:00:00+08:00")
        self.assertEqual(calls["n"], 3)
        self.assertTrue(response["ledger_persistence"]["retried"])
        self.assertEqual(response["ledger_persistence"]["attempts"], 3)
        rows = self.pipeline.ledger.list_receipts(session_id="SES-RETRY-OK")
        self.assertEqual(len(rows), 1)
        self.assertEqual([t.turn_no for t in self.pipeline.coref_tracker.get_history("SES-RETRY-OK")], [1])
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)

    def test_terminal_append_failure_rolls_back_turn_and_followup_has_no_antecedent(self) -> None:
        def dead_append(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        self.pipeline.ledger.append_receipt = dead_append  # type: ignore[assignment]
        with self.assertRaises(LedgerPersistenceError) as ctx:
            self.ask(
                "SES-RETRY-FAIL",
                "ONCO-2026-III 肾功能 eGFR 和总胆红素阈值",
                "2026-11-16T09:00:00+08:00",
            )
        self.assertEqual(ctx.exception.attempts, 3)

        # The unwritten round leaves no dialog history, pins, or ledger rows.
        self.assertEqual(self.pipeline.coref_tracker.get_history("SES-RETRY-FAIL"), ())
        self.assertEqual(self.pipeline.expiry_checker.get_session_pins("SES-RETRY-FAIL"), ())
        self.assertEqual(self.pipeline.ledger.list_receipts(session_id="SES-RETRY-FAIL"), [])

        # Restore the real append path; a pure-pronoun follow-up must start at
        # turn 1 with no resolution against the failed round.
        del self.pipeline.ledger.append_receipt
        followup = self.ask(
            "SES-RETRY-FAIL", "这项指标的阈值现在是多少？", "2026-11-16T10:00:00+08:00"
        )
        self.assertEqual(followup["turn_no"], 1)
        self.assertEqual(followup["resolved_query"]["resolutions"], [])
        self.assertEqual(followup["resolved_query"]["active_context_terms"], [])
        rows = self.pipeline.ledger.list_receipts(session_id="SES-RETRY-FAIL")
        self.assertEqual([row.turn_no for row in rows], [1])
        self.assertEqual(
            [t.turn_no for t in self.pipeline.coref_tracker.get_history("SES-RETRY-FAIL")], [1]
        )

    def test_http_ask_returns_itemized_and_terminal_ledger_failure_returns_503(self) -> None:
        httpd = create_server("127.0.0.1", 0, self.pipeline)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            def post(payload: dict) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/ask",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            ok_status, ok_body = post({
                "session_id": "SES-HTTP-ITEM",
                "protocol_id": "ONCO-2026-III",
                "site_id": "SITE-BJ-01",
                "user_id": "crc_lin_01",
                "asked_at": "2026-11-16T09:00:00+08:00",
                "query": "eGFR 和总胆红素的筛选阈值是多少？",
            })
            self.assertEqual(ok_status, 200)
            self.assertEqual(ok_body["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
            self.assertEqual(ok_body["itemized"]["total_items"], 2)

            def dead_append(*args, **kwargs):
                raise RuntimeError("ledger backend unavailable")

            self.pipeline.ledger.append_receipt = dead_append  # type: ignore[assignment]
            fail_status, fail_body = post({
                "session_id": "SES-HTTP-FAIL",
                "protocol_id": "ONCO-2026-III",
                "site_id": "SITE-BJ-01",
                "user_id": "crc_lin_01",
                "asked_at": "2026-11-16T09:05:00+08:00",
                "query": "eGFR 阈值是多少？",
            })
            self.assertEqual(fail_status, 503)
            self.assertEqual(fail_body["error_code"], "LEDGER_RECEIPT_PERSISTENCE_FAILED")
            self.assertTrue(fail_body["retryable"])
            self.assertEqual(fail_body["attempts"], 3)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


class TestSampleReplayCarriesItemizedBlocks(ItemizedWorkflowTestBase):
    def test_replay_four_turns_each_have_itemized_checklist(self) -> None:
        results = self.pipeline.replay_sample_sessions(SAMPLE_DIR / "crc_multiturn_sessions.json")
        self.assertEqual(len(results), 4)
        for response in results:
            self.assertIsNotNone(response["itemized"])
            self.assertGreaterEqual(response["itemized"]["total_items"], 1)
            self.assertIn("delivery_gate", response)
        first_turn = results[0]["itemized"]
        self.assertEqual(first_turn["total_items"], 2)
        self.assertEqual(first_turn["release_mode"], "ALL_ITEMS_RELEASED")
        # Turn 3 re-checks renal + brain metastasis after AMD-3.0 upgrade.
        turn3 = results[2]["itemized"]
        subject_keys = [item["subject_key"] for item in turn3["items"]]
        self.assertIn("egfr", subject_keys)
        self.assertIn("brain_metastasis", subject_keys)
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)


if __name__ == "__main__":
    unittest.main()
