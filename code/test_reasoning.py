"""Step 3 comparison, creative, test-feasibility, and plan checks."""

import copy
import unittest

from evidence import DATASET, EvidenceRepository
from reasoning import check_reasoning, complete_plan


class ReasoningTests(unittest.TestCase):
    def test_sample_comparison_and_creative_attribution(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            first = complete_plan(repository.get_case("case_01"), repository.dataset)
            cups = complete_plan(repository.get_case("case_32"), repository.dataset)
            opening = complete_plan(repository.get_case("case_34"), repository.dataset)
        completed = first["comparisons_json"][0]
        self.assertEqual(completed["comparison_id"], "ab-test_01")
        self.assertEqual([a["primary"]["value"] for a in completed["arm_results"]], [6.0, 9.0])
        self.assertEqual([a["secondary"]["meets_limit"] for a in completed["arm_results"]], [False, True])
        self.assertEqual(first["comparisons_json"][1]["varied"], ["video opening"])
        self.assertTrue(first["creative_recommendations_json"][0]["reference"].startswith("00:"))
        self.assertIsNone(cups["comparisons_json"][0]["isolated_element"])
        self.assertEqual(cups["comparisons_json"][1]["varied"], ["cup count"])
        self.assertIn("One Da Hong Pao", cups["creative_recommendations_json"][0]["reference"])
        self.assertEqual(opening["allocations_json"], [])
        self.assertIn("04", opening["creative_recommendations_json"][0]["reference"])

    def test_test_cost_and_timeline(self):
        with EvidenceRepository(DATASET) as repository:
            budget = complete_plan(repository.get_case("case_91"), repository.dataset)
            review = complete_plan(repository.get_case("case_426"), repository.dataset)
            slots = complete_plan(repository.get_case("case_433"), repository.dataset)
        test = budget["comparisons_json"][-1]
        self.assertEqual(test["estimated_cost_usd"], 48)
        self.assertEqual(test["available_for_test_usd"], 27)
        self.assertFalse(test["fits_budget"])
        test = review["comparisons_json"][-1]
        self.assertEqual(test["estimated_cost_usd"], 46)
        self.assertEqual(test["result_date"], "2026-12-14")
        self.assertFalse(test["fits_deadline"])
        test = slots["comparisons_json"][-1]
        self.assertEqual(test["selected_slot"], "accelerated")
        self.assertEqual(test["result_date"], "2026-02-25")

    def test_approval_changes_rollout(self):
        with EvidenceRepository(DATASET) as repository:
            results = {case: complete_plan(repository.get_case(case), repository.dataset)
                       for case in ("case_61", "case_64", "case_236", "case_638", "case_639")}
        self.assertEqual(results["case_61"]["allocations_json"][0]["ad_variant_id"], "ad_64")
        self.assertEqual(results["case_64"]["allocations_json"][0]["ad_variant_id"], "ad_132")
        self.assertEqual(results["case_236"]["allocations_json"][0]["ad_variant_id"], "ad_13")
        self.assertEqual(results["case_638"]["allocations_json"][0]["ad_variant_id"], "ad_188")
        self.assertEqual(results["case_639"]["allocations_json"], [])
        self.assertEqual(results["case_639"]["creative_recommendations_json"][0]["element"],
                         "locked storefront image")
        self.assertIn("Waluj", results["case_639"]["creative_recommendations_json"][0]["reference"])

    def test_served_video_window_citation(self):
        with EvidenceRepository(DATASET) as repository:
            plan = complete_plan(repository.get_case("case_612"), repository.dataset)
        visual = next(r for r in plan["creative_recommendations_json"]
                      if r["element"] == "served video window")
        self.assertIn("$25 per line", visual["observed_detail"])
        self.assertTrue(plan["guardrails"]["G9_creative_citations"])

    def test_reasoning_checks_reject_tampering(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            pack = repository.get_case("case_01")
            original = complete_plan(pack, repository.dataset)
        no_ref = copy.deepcopy(original)
        no_ref["evidence_refs_json"] = []
        self.assertFalse(check_reasoning(pack, no_ref)["G6_evidence_traceability"])
        false_credit = copy.deepcopy(original)
        false_credit["comparisons_json"][0]["isolated_element"] = "video opening"
        self.assertFalse(check_reasoning(pack, false_credit)["G7_attribution_honesty"])
        bad_reference = copy.deepcopy(original)
        bad_reference["creative_recommendations_json"][0]["reference"] = "99:99"
        self.assertFalse(check_reasoning(pack, bad_reference)["G9_creative_citations"])

    def test_all_scored_plans_build_with_hard_checks(self):
        with EvidenceRepository(DATASET) as repository:
            for case_id in repository.requests:
                with self.subTest(case_id=case_id):
                    plan = complete_plan(repository.get_case(case_id), repository.dataset)
                    self.assertTrue(all(plan["guardrails"].values()))
                    analyzed = [comparison for comparison in plan["comparisons_json"]
                                if comparison["status"] == "analyzed"]
                    if analyzed:
                        self.assertIn(f"Completed comparison {analyzed[0]['comparison_id']}",
                                      plan["rationale"])
                    else:
                        self.assertNotIn("Completed comparison", plan["rationale"])


if __name__ == "__main__":
    unittest.main()
