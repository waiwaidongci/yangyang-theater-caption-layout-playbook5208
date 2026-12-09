"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class CaptionControlTests(EvidenceCase):
    def test_exact_firmware_upper_boundary_is_excluded(self):
        self.seed()
        self.assertTrue(self.find(firmware=44)["decision"]["issuable"])
        self.assertEqual(self.find(firmware=45)["decision"]["state"], "evidence_unavailable")

    def test_device_specific_step_beats_generic_control_note(self):
        self.seed()
        self.amend("generic-entry", {"control": "generic", "instruction": "进入设置列表。"})
        current = self.find()["decision"]
        self.assertEqual(current["instructions"][0]["instruction"], "按遥控器的字幕键。")

    def test_similar_stage_needs_its_own_operating_steps(self):
        self.seed()
        self.assertEqual(self.find(stage="restoring-captions")["decision"]["state"], "evidence_unavailable")

    def test_distinct_release_tracks_cannot_patch_missing_step(self):
        self.seed()
        replacement = self.sample["initial"]["rows"][2]
        altered = replacement["record"] | {"track": "morning-run"}
        self.patch("change-track", [replacement | {"record": altered}])
        result = self.find()["decision"]
        self.assertEqual(result["state"], "layout_guide_incomplete")
        self.assertEqual(result["missing"], ["confirm"])
