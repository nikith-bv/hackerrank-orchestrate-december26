"""Step 4 API-vision verdict rules without changing the Step 3 agent."""

import unittest

from evidence import DATASET, EvidenceRepository
from evaluation.evaluate import RawEvaluator
from evaluation.visual_verify import claims_for_plan
from reasoning import complete_plan


class VisualEvaluatorTests(unittest.TestCase):
    def test_corrected_hersheys_frame_claim(self):
        with EvidenceRepository(DATASET) as agent, RawEvaluator(DATASET) as judge:
            plan = complete_plan(agent.get_case("case_86"), agent.dataset)
            claim = claims_for_plan(plan, judge._case("case_86"), judge.dataset)[0]
        self.assertIn("stands in the aisle", claim["visual_hypothesis"])
        self.assertNotIn("sitting", claim["visual_hypothesis"])
        self.assertEqual(claim["catalog_attribution"], [])

    def test_samsung_model_identity_comes_from_linked_catalog(self):
        with EvidenceRepository(DATASET) as agent, RawEvaluator(DATASET) as judge:
            plan = complete_plan(agent.get_case("case_456"), agent.dataset)
            data = judge._case("case_456")
            claim = claims_for_plan(plan, data, judge.dataset)[0]
            self.assertEqual(claim["catalog_attribution"][0]["model"], "Fold8")
            self.assertEqual(claim["catalog_attribution"][0]["source_id"], "ad_194")
            self.assertNotIn("Fold8", claim["visual_hypothesis"])
            self.assertIn("Quick Share", claim["visual_hypothesis"])
            for delivery in data["deliveries"]:
                if delivery["ad_id"] == "ad_194":
                    delivery["ad"]["ad_copy"] = "Explore file sharing."
            without_catalog = claims_for_plan(plan, data, judge.dataset)[0]
            self.assertEqual(without_catalog["catalog_attribution"], [])
            self.assertIn("Fold8", without_catalog["visual_hypothesis"])

    def test_claim_is_bound_to_raw_asset_and_served_window(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as agent, \
                RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            pack = agent.get_case("case_01")
            plan = complete_plan(pack, agent.dataset)
            claims = claims_for_plan(plan, judge._case("case_01"), judge.dataset)
            self.assertEqual(len(claims), 1)
            claim = claims[0]
            self.assertEqual(claim["source_id"], "video-segment_02")
            self.assertEqual(len(claim["served_window_ms"]), 2)
            self.assertEqual(len(claim["asset_sha256"]), 64)

    def test_three_visual_classifiers(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as agent, \
                RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            plan = complete_plan(agent.get_case("case_01"), agent.dataset)
            claim = claims_for_plan(plan, judge._case("case_01"), judge.dataset)[0]
            self.assertEqual(judge.evaluate(plan)["verdict"], "WARN")
            record = {"claim_id": claim["claim_id"], "asset_sha256": claim["asset_sha256"],
                      "source_id": claim["source_id"], "supporting_detail": "Visible phone scene.",
                      "frame_seconds": sum(claim["served_window_ms"]) / 2000,
                      "response_id": "resp_test"}
            judge.visual_results[claim["claim_id"]] = {**record, "verdict": "verified"}
            self.assertEqual(judge.evaluate(plan)["verdict"], "PASS")
            judge.visual_results[claim["claim_id"]] = {**record, "verdict": "contradicted"}
            self.assertIn("creative:visual_claim_contradicted", judge.evaluate(plan)["failures"])
            judge.visual_results[claim["claim_id"]] = {**record, "asset_sha256": "wrong",
                                                       "verdict": "verified"}
            self.assertEqual(judge.evaluate(plan)["verdict"], "WARN")


if __name__ == "__main__":
    unittest.main()
