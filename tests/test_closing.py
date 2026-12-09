"""Acceptance tests for the post-close night-shift closing summary.

Covers the task contract:
  * 48 tickets / 12 forfeiture / 36 readable canonical scenario;
  * entry returns total, completed, pending and dispatch counts quickly;
  * forfeiture original text never reaches any summary/list/dispatch response;
  * the total is never reduced to the readable subset;
  * permission restoration or receipt expiry puts re-adjudicated tickets on
    the night-shift checklist and keeps dispatch history queryable;
  * a failed rebuild keeps the previous published version;
  * rerunning the same closing reuses the single summary version.
"""
from http.client import HTTPConnection
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from contextlib import redirect_stdout

from service.application import Application
from service.cli import main as cli_main
from service.domain import workflow
from service.http_api import ApiServer
from tests.test_cycle import EvidenceCase

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "closing.json"
CLOSING_ID = "BC-20261209-EVE"
SECRET_MARKER = "SECRET-FORFEIT-ORIGINAL-7Q3X-MARKER"


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def flatten_text(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from flatten_text(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from flatten_text(item)


def assert_no_forfeiture_text(testcase, *payloads, marker=SECRET_MARKER):
    for payload in payloads:
        serialized = json.dumps(payload, ensure_ascii=False)
        testcase.assertNotIn(marker, serialized)
        for text in flatten_text(payload):
            testcase.assertNotIn(marker, text)
        # No projection may carry the original-text fields.
        def walk_keys(node):
            if isinstance(node, dict):
                testcase.assertTrue(
                    not ({"content", "text", "original", "原文"} & node.keys()),
                    f"Original-text key leaked in {node.keys()}")
                for child in node.values():
                    walk_keys(child)
            elif isinstance(node, list):
                for child in node:
                    walk_keys(child)
        walk_keys(payload)


class ClosingSummaryTests(EvidenceCase):
    def build_canonical(self):
        return self.call("build-closing-summary", load_fixture())

    def test_canonical_48_12_36_counts(self):
        result = self.build_canonical()
        self.assertEqual(result["closing_id"], CLOSING_ID)
        self.assertEqual(result["version"], 1)
        self.assertFalse(result["replayed"])
        # The four headline numbers from the handover entry.
        self.assertEqual(result["total"], 48)
        self.assertEqual(result["completed"], 31)
        self.assertEqual(result["pending"], 17)
        self.assertEqual(result["dispatched"], 2)
        self.assertEqual(result["counts"],
                         {"total": 48, "completed": 31, "pending": 17, "dispatched": 2})
        # Aliases for callers that prefer explicit count names.
        self.assertEqual(result["total_count"], 48)
        self.assertEqual(result["completed_count"], 31)
        self.assertEqual(result["pending_count"], 17)
        self.assertEqual(result["dispatch_count"], 2)
        # The manifest composition and the readable subset.
        self.assertEqual(result["tickets"],
                         {"total": 48, "problem": 36, "forfeiture": 12,
                          "readable": 36, "unreadable": 12})
        # Five review-closed forfeiture tickets with expired receipts are bumped
        # from raw completed (36) to effective pending.
        self.assertEqual(result["completed_raw"], 36)
        self.assertEqual(result["pending_raw"], 12)
        self.assertEqual(result["reclassified_to_pending"], 5)
        self.assertEqual(result["completed"] + result["pending"], result["total"])
        night = result["night_shift"]
        self.assertEqual(night["count"], 6)
        self.assertEqual(night["ticket_ids"],
                         ["FS-01", "FS-02", "FS-03", "FS-04", "FS-05", "FS-12"])
        self.assertTrue(result["redaction"]["forfeiture_original_included"] is False)

    def test_total_must_not_shrink_to_readable_subset(self):
        result = self.build_canonical()
        self.assertGreater(result["tickets"]["readable"], 0)
        self.assertEqual(result["tickets"]["readable"], 36)
        # The unreadable sealed forfeiture records still count in the total.
        self.assertEqual(result["total"],
                         result["tickets"]["readable"] + result["tickets"]["unreadable"])
        self.assertEqual(result["total"], 48)

    def test_forfeiture_original_text_never_appears_in_summary_outputs(self):
        secret_manifest = {
            "closing_id": "BC-SECRET-1",
            "closed_at": 202612092200,
            "tickets": [
                {"ticket_id": "FS-SECRET", "kind": "forfeiture", "status": "completed",
                 "review_closed": True, "readable": False,
                 "content": f"失权单封存原文 {SECRET_MARKER}：不得进入汇总。",
                 "receipt": {"id": "RC-SECRET", "expires_at": 202612092000}},
                {"ticket_id": "WT-SECRET", "kind": "problem", "status": "pending",
                 "content": "普通问题原文 ORDINARY-TEXT-MARKER-111"},
            ],
            "dispatches": [{"dispatch_id": "DP-SECRET-1", "ticket_id": "FS-SECRET",
                            "crew": "夜班一组"}],
        }
        built = self.call("build-closing-summary", secret_manifest)
        summary = self.call("get-closing-summary", {"closing_id": "BC-SECRET-1"})
        night = self.call("list-night-shift", {"closing_id": "BC-SECRET-1"})
        dispatches = self.call("list-closing-dispatches", {"closing_id": "BC-SECRET-1"})
        night_alias = self.call("night-shift-list", {"closing_id": "BC-SECRET-1"})
        assert_no_forfeiture_text(self, built, summary, night, dispatches, night_alias)
        # The original is still stored for intake traceability inside the service.
        with self.app.storage.connection() as db:
            stored = db.execute(
                "SELECT content FROM closing_tickets WHERE closing_id=? AND ticket_id=?",
                ("BC-SECRET-1", "FS-SECRET")).fetchone()[0]
        self.assertIn(SECRET_MARKER, stored)

    def test_rerun_same_closing_does_not_create_second_summary(self):
        manifest = load_fixture()
        first = self.call("build-closing-summary", manifest)
        second = self.call("build-closing-summary", manifest)
        self.assertEqual((first["version"], first["replayed"]), (1, False))
        self.assertEqual((second["version"], second["replayed"]), (1, True))
        with self.app.storage.connection() as db:
            versions = db.execute(
                "SELECT COUNT(*) FROM closing_summary_versions WHERE closing_id=?",
                (CLOSING_ID,)).fetchone()[0]
            tickets = db.execute(
                "SELECT COUNT(*) FROM closing_tickets WHERE closing_id=?",
                (CLOSING_ID,)).fetchone()[0]
            orders = db.execute(
                "SELECT COUNT(*) FROM closing_dispatches WHERE closing_id=?",
                (CLOSING_ID,)).fetchone()[0]
            current = db.execute(
                "SELECT current_version FROM closing_batches WHERE closing_id=?",
                (CLOSING_ID,)).fetchone()[0]
        self.assertEqual((versions, tickets, orders, current), (1, 48, 2, 1))

    def test_failed_rebuild_keeps_the_previous_version(self):
        self.build_canonical()
        bad = load_fixture()
        bad["tickets"] = [{"ticket_id": "BAD-1", "kind": "unexpected-kind"}]
        self.expect_error("build-closing-summary", bad, 422, "invalid_action_input")
        duplicate = load_fixture()
        duplicate["tickets"] = [
            {"ticket_id": "DUP-1", "kind": "problem"},
            {"ticket_id": "DUP-1", "kind": "problem"},
        ]
        self.expect_error("build-closing-summary", duplicate, 422, "invalid_action_input")
        current = self.call("get-closing-summary", {"closing_id": CLOSING_ID})
        self.assertEqual(current["version"], 1)
        self.assertEqual(current["counts"],
                         {"total": 48, "completed": 31, "pending": 17, "dispatched": 2})
        with self.app.storage.connection() as db:
            rows = db.execute(
                "SELECT version FROM closing_summary_versions WHERE closing_id=? ORDER BY version",
                (CLOSING_ID,)).fetchall()
            current_version = db.execute(
                "SELECT current_version FROM closing_batches WHERE closing_id=?",
                (CLOSING_ID,)).fetchone()[0]
        self.assertEqual([r[0] for r in rows], [1])
        self.assertEqual(current_version, 1)

    def test_historical_version_stays_queryable_after_republish(self):
        self.build_canonical()
        self.call("restore-closing-permission",
                  {"closing_id": CLOSING_ID, "ticket_ids": ["FS-09", "FS-10", "FS-11"]})
        current = self.call("get-closing-summary", {"closing_id": CLOSING_ID})
        old = self.call("get-closing-summary",
                        {"closing_id": CLOSING_ID, "version": 1})
        self.assertEqual(current["version"], 2)
        self.assertEqual(current["night_shift"]["count"], 9)
        self.assertEqual(old["version"], 1)
        self.assertEqual(old["night_shift"]["count"], 6)
        self.expect_error("get-closing-summary",
                          {"closing_id": CLOSING_ID, "version": 99},
                          404, "closing_version_unknown")

    def test_receipt_expiry_reclassifies_review_closed_forfeiture(self):
        expired = {
            "closing_id": "C-EXP", "closed_at": 202612092200,
            "tickets": [{
                "ticket_id": "F1", "kind": "forfeiture", "status": "completed",
                "review_closed": True, "readable": False,
                "receipt": {"id": "RC-F1", "expires_at": 202612092000}}],
        }
        result = self.call("build-closing-summary", expired)
        self.assertEqual((result["total"], result["completed"], result["pending"]), (1, 0, 1))
        night = self.call("list-night-shift", {"closing_id": "C-EXP"})
        self.assertEqual(night["ticket_ids"], ["F1"])
        self.assertEqual(night["items"][0]["triggers"], ["receipt_expired"])
        self.assertEqual(night["items"][0]["re_verdict"], "rejudged")

        valid = {
            "closing_id": "C-OK", "closed_at": 202612092200,
            "tickets": [{
                "ticket_id": "F2", "kind": "forfeiture", "status": "completed",
                "review_closed": True, "readable": False,
                "receipt": {"id": "RC-F2", "expires_at": 202612101200}}],
        }
        ok = self.call("build-closing-summary", valid)
        self.assertEqual((ok["completed"], ok["pending"]), (1, 0))
        self.assertEqual(self.call("list-night-shift", {"closing_id": "C-OK"})["count"], 0)

        flagged = {
            "closing_id": "C-FLAG",
            "tickets": [{"ticket_id": "F3", "kind": "forfeiture", "status": "pending",
                         "receipt_expired": True}],
        }
        self.call("build-closing-summary", flagged)
        self.assertEqual(self.call("list-night-shift", {"closing_id": "C-FLAG"})["ticket_ids"], ["F3"])

    def test_permission_restore_puts_forfeiture_on_night_list(self):
        manifest = {
            "closing_id": "C-PERM", "closed_at": 100,
            "tickets": [
                {"ticket_id": "F4", "kind": "forfeiture", "status": "pending", "readable": False},
                {"ticket_id": "W1", "kind": "problem", "status": "pending"},
            ],
        }
        built = self.call("build-closing-summary", manifest)
        self.assertEqual(built["night_shift"]["count"], 0)
        restore = self.call("restore-closing-permission", {"closing_id": "C-PERM"})
        self.assertEqual(restore["restored"], ["F4"])
        self.assertEqual(restore["changed"], 1)
        self.assertEqual(restore["version"], 2)
        night = self.call("list-closing-night-shift", {"closing_id": "C-PERM"})
        self.assertEqual(night["count"], 1)
        item = night["items"][0]
        self.assertEqual(item["ticket_id"], "F4")
        self.assertEqual(item["triggers"], ["permission_restored"])
        self.assertEqual(item["permission"], "restored")
        self.assertTrue(item["readable"])
        # Targeted restore of an unknown ticket is a 404.
        self.expect_error("restore-closing-permission",
                          {"closing_id": "C-PERM", "ticket_ids": ["GONE"]},
                          404, "closing_ticket_unknown")

    def test_dispatch_is_created_linked_and_queryable(self):
        self.build_canonical()
        # FS-03 is an expired-receipt review-closed forfeiture already on the
        # night-shift checklist and has no dispatch yet.
        created = self.call("dispatch-closing-ticket", {
            "closing_id": CLOSING_ID, "ticket_id": "FS-03",
            "crew": "夜班三组", "dispatch_id": "DP-T-03"})
        self.assertEqual(created["dispatch_id"], "DP-T-03")
        self.assertEqual(created["crew"], "夜班三组")
        self.assertEqual(created["status"], "assigned")
        self.assertFalse(created["replayed"])
        self.assertEqual(created["summary"]["dispatched"], 3)
        listing = self.call("list-closing-dispatches", {"closing_id": CLOSING_ID})
        self.assertEqual(listing["count"], 3)
        self.assertEqual([d["dispatch_id"] for d in listing["dispatches"]],
                         ["DP-CANON-01", "DP-CANON-02", "DP-T-03"])
        filtered = self.call("list-ticket-dispatches",
                             {"closing_id": CLOSING_ID, "ticket_id": "FS-03"})
        self.assertEqual([d["dispatch_id"] for d in filtered["dispatches"]], ["DP-T-03"])
        # The night item now carries its dispatch linkage.
        night = self.call("list-night-shift", {"closing_id": CLOSING_ID})
        fs03 = next(item for item in night["items"] if item["ticket_id"] == "FS-03")
        self.assertEqual(fs03["dispatch_ids"], ["DP-T-03"])
        # Same identifier and assignment replays without a new order.
        replay = self.call("dispatch-closing-ticket", {
            "closing_id": CLOSING_ID, "ticket_id": "FS-03",
            "crew": "夜班三组", "dispatch_id": "DP-T-03"})
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.call("list-closing-dispatches",
                                  {"closing_id": CLOSING_ID})["count"], 3)
        # Same identifier bound to another assignment conflicts.
        self.expect_error("dispatch-closing-ticket", {
            "closing_id": CLOSING_ID, "ticket_id": "FS-03",
            "crew": "夜班四组", "dispatch_id": "DP-T-03"}, 409, "dispatch_conflict")
        # Dispatching an unknown ticket is rejected.
        self.expect_error("dispatch-closing-ticket", {
            "closing_id": CLOSING_ID, "ticket_id": "NO-SUCH", "crew": "夜班三组"},
            404, "closing_ticket_unknown")

    def test_chinese_domain_aliases_are_accepted(self):
        result = self.call("build-closing-summary", {
            "closing_id": "闭场-2026-01",
            "closed_at": 100,
            "tickets": [
                {"问题单号": "失权-1", "类别": "失权单", "状态": "已办结",
                 "复核办结": True, "可读": False, "回执过期": True},
                {"问题单号": "问题-1", "类别": "问题单", "状态": "待处理"},
            ],
        })
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["tickets"]["forfeiture"], 1)
        self.assertEqual((result["completed"], result["pending"]), (0, 2))
        night = self.call("list-night-shift", {"closing_id": "闭场-2026-01"})
        self.assertEqual(night["ticket_ids"], ["失权-1"])

    def test_boolean_and_review_only_completion_markers(self):
        bool_manifest = {"closing_id": "C-BOOL", "closed_at": 1, "tickets": [
            {"ticket_id": "B1", "kind": "forfeiture", "completed": True,
             "readable": False, "receipt_expired": True},
            {"ticket_id": "B2", "kind": "problem", "done": True},
            {"ticket_id": "B3", "kind": "problem", "closed": False},
        ]}
        result = self.call("build-closing-summary", bool_manifest)
        self.assertEqual((result["total"], result["completed"], result["pending"]), (3, 1, 2))
        self.assertEqual(self.call("list-night-shift", {"closing_id": "C-BOOL"})["ticket_ids"], ["B1"])

        review_only = {"closing_id": "C-REV", "closed_at": 100, "tickets": [
            {"ticket_id": "R1", "kind": "forfeiture", "review_closed": True,
             "readable": False, "receipt": {"expires_at": 50}}]}
        reviewed = self.call("build-closing-summary", review_only)
        self.assertEqual((reviewed["completed"], reviewed["pending"]), (0, 1))
        self.assertEqual(self.call("list-night-shift", {"closing_id": "C-REV"})["ticket_ids"], ["R1"])

    def test_action_aliases_are_registered(self):
        for name in ("ingest-closing-handover", "build-closing-summary",
                     "generate-closing-summary", "get-closing-summary",
                     "read-closing-summary", "list-night-shift", "night-shift-list",
                     "dispatch-closing-ticket", "list-closing-dispatches",
                     "restore-closing-permission"):
            self.assertIn(name, workflow.ACTIONS)
            self.assertIn(name, self.app.actions)

    def test_unknown_and_invalid_lookups(self):
        self.expect_error("get-closing-summary", {"closing_id": "NOT-BUILT"},
                          404, "closing_summary_unknown")
        self.expect_error("build-closing-summary", {}, 422, "invalid_action_input")
        self.expect_error("ingest-closing-handover",
                          {"closing_id": "C-X", "tickets": []}, 422, "invalid_action_input")
        self.expect_error("build-closing-summary",
                          {"closing_id": "bad id!"}, 422, "invalid_action_input")

    def test_summary_returns_within_five_seconds(self):
        manifest = load_fixture()
        started = time.perf_counter()
        result = self.call("build-closing-summary", manifest)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 5.0, f"canonical summary took {elapsed:.3f}s")
        self.assertEqual(result["total"], 48)
        # A larger 1000-ticket batch (the admission cap) must also stay under 5s.
        big = {
            "closing_id": "BC-BIG",
            "closed_at": 9,
            "tickets": [
                {"ticket_id": f"T-{i:04d}",
                 "kind": "forfeiture" if i % 8 == 0 else "problem",
                 "status": "completed" if i % 2 == 0 else "pending",
                 "readable": i % 8 != 0,
                 "content": f"批量问题原文 {i}" * 4}
                for i in range(1000)
            ],
        }
        started = time.perf_counter()
        big_result = self.call("build-closing-summary", big)
        big_elapsed = time.perf_counter() - started
        self.assertLess(big_elapsed, 5.0, f"1000-ticket summary took {big_elapsed:.3f}s")
        self.assertEqual(big_result["total"], 1000)


class ClosingCliTests(unittest.TestCase):
    def test_cli_build_and_query(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "closing-cli.sqlite3"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = cli_main(["--db", str(db), "build-closing-summary",
                               "--input", str(FIXTURE)])
            self.assertEqual(rc, 0, stdout.getvalue())
            envelope = json.loads(stdout.getvalue())
            self.assertEqual(envelope["result"]["total"], 48)
            stdout2 = io.StringIO()
            with redirect_stdout(stdout2):
                rc2 = cli_main(["--db", str(db), "get-closing-summary",
                                "--json", json.dumps({"closing_id": CLOSING_ID})])
            self.assertEqual(rc2, 0)
            query = json.loads(stdout2.getvalue())
            self.assertEqual(query["result"]["counts"]["dispatched"], 2)


class ClosingHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.app = Application(Path(cls.temp.name) / "closing-http.sqlite3",
                              workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        cls.api = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.api.server_close)
        cls.worker = Thread(target=cls.api.serve_forever,
                            kwargs={"poll_interval": 0.02}, daemon=True)
        cls.worker.start()
        cls.addClassCleanup(cls.worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)
        cls.app.dispatch("build-closing-summary", load_fixture())
        cls.app.dispatch("build-closing-summary", {
            "closing_id": "BC-SECRET-HTTP", "closed_at": 1,
            "tickets": [{"ticket_id": "FS-H", "kind": "forfeiture",
                         "status": "completed", "readable": False,
                         "content": f"HTTP 泄露探测 {SECRET_MARKER}",
                         "receipt_expired": True}]})

    def request(self, method, path, body=None, headers=None, raw=False):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        text = response.read().decode("utf-8")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        if raw:
            return response.status, text
        return response.status, json.loads(text)

    def test_summary_night_and_dispatch_routes(self):
        code, summary = self.request("GET", f"/v1/closings/{CLOSING_ID}/summary")
        self.assertEqual(code, 200)
        self.assertEqual(summary["counts"],
                         {"total": 48, "completed": 31, "pending": 17, "dispatched": 2})
        # Bare closing path and singular /v1/closing/ prefix both resolve.
        code, bare = self.request("GET", f"/v1/closings/{CLOSING_ID}")
        self.assertEqual((code, bare["total"]), (200, 48))
        code, singular = self.request("GET", f"/v1/closing/{CLOSING_ID}/summary")
        self.assertEqual((code, singular["version"]), (200, 1))
        code, night = self.request("GET", f"/v1/closings/{CLOSING_ID}/night-shift")
        self.assertEqual((code, night["count"]), (200, 6))
        code, dispatches = self.request("GET", f"/v1/closings/{CLOSING_ID}/dispatches")
        self.assertEqual((code, dispatches["count"]), (200, 2))
        code, filtered = self.request(
            "GET", f"/v1/closings/{CLOSING_ID}/dispatches?ticket_id=FS-01")
        self.assertEqual([d["ticket_id"] for d in filtered["dispatches"]], ["FS-01"])
        code, error = self.request("GET", "/v1/closings/UNKNOWN-CLOSING/summary")
        self.assertEqual((code, error["error"]["code"]), (404, "closing_summary_unknown"))
        code, bad_version = self.request(
            "GET", f"/v1/closings/{CLOSING_ID}/summary?version=0")
        self.assertEqual((code, bad_version["error"]["code"]), (400, "invalid_closing_request"))
        code, bad_query = self.request(
            "GET", f"/v1/closings/{CLOSING_ID}/night-shift?limit=2")
        self.assertEqual(code, 400)

    def test_secret_forfeiture_text_not_served_over_http(self):
        for path in ("/v1/closings/BC-SECRET-HTTP/summary",
                     "/v1/closings/BC-SECRET-HTTP/night-shift",
                     "/v1/closings/BC-SECRET-HTTP/dispatches"):
            status, text = self.request("GET", path, raw=True)
            self.assertEqual(status, 200, text)
            self.assertNotIn(SECRET_MARKER, text)

    def test_post_action_build_over_http_is_idempotent(self):
        body = FIXTURE.read_bytes()
        code, envelope = self.request(
            "POST", "/v1/actions/build-closing-summary", body,
            {"Content-Type": "application/json"})
        self.assertEqual(code, 200)
        self.assertEqual(envelope["result"]["total"], 48)
        self.assertTrue(envelope["result"]["replayed"])
        self.assertFalse(envelope["replayed"])
