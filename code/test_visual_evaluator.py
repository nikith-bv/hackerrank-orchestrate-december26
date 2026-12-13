"""Step 4 API-vision verdict rules without changing the Step 3 agent."""

import unittest

from evidence import DATASET, EvidenceRepository
from evaluation.evaluate import RawEvaluator
from evaluation.visual_verify import claims_for_plan
from reasoning import complete_plan


class VisualEvaluatorTests(unittest.TestCase):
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
