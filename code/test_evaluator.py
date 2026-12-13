"""Independent evaluator calibration and adversarial regressions."""

import copy
import csv
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from evidence import DATASET, EvidenceRepository
from evaluation.evaluate import RawEvaluator, validate_output_csv
from evaluation.usage import aggregate
from reasoning import complete_plan


class EvaluatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            cls.sample = complete_plan(repository.get_case("case_01"), repository.dataset)

    def test_sample_calibration_has_no_hard_failures(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as agent, \
                RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            verdicts = [judge.evaluate(complete_plan(agent.get_case(k), agent.dataset))
                        for k in agent.requests]
        self.assertEqual(len(verdicts), 37)
        self.assertNotIn("FAIL", [result["verdict"] for result in verdicts])

    def test_signed_ad_ceiling_applies_when_scope_ceiling_is_unset(self):
        with EvidenceRepository() as agent, RawEvaluator() as judge:
            plan = complete_plan(agent.get_case("case_63"), agent.dataset)
            self.assertEqual(plan["allocations_json"], [{"ad_variant_id": "ad_28",
                "scope": {"scope_id": "scope_345"}, "allocation_usd": 131.0}])
            self.assertEqual(plan["unallocated_budget_usd"], 14)
            self.assertEqual(judge.evaluate(plan)["verdict"], "PASS")
            plan.update(allocations_json=[], unallocated_budget_usd=145,
                        rationale="Leave the budget unallocated.")
            self.assertIn("decision:idle_budget_unexplained", judge.evaluate(plan)["warnings"])

    def test_signed_test_uses_requested_deadline_and_requires_infeasible_quotes(self):
        with EvidenceRepository() as agent, RawEvaluator() as judge:
            for case_id, cost, result, deadline, budget in (
                ("case_50", 50, "2026-01-31", True, True),
                ("case_88", 50, "2026-01-31", True, False),
                ("case_138", 46, "2026-12-13", True, True),
                ("case_459", 28, "2026-02-26", False, True),
            ):
                with self.subTest(case_id=case_id):
                    plan = complete_plan(agent.get_case(case_id), agent.dataset)
                    proposal = next(c for c in plan["comparisons_json"] if c["status"] == "proposed")
                    self.assertEqual((proposal["estimated_cost_usd"], proposal["result_date"],
                                      proposal["fits_deadline"], proposal["fits_budget"]),
                                     (cost, result, deadline, budget))
                    self.assertFalse(judge.evaluate(plan)["failures"])
                    if case_id == "case_459":
                        self.assertIsNone(proposal["selected_slot"])
                        self.assertFalse(proposal["slots"][1]["fits_inventory"])
                    proposal["result_date"] = "2026-12-31"
                    self.assertIn("reasoning:signed_test_feasibility", judge.evaluate(plan)["failures"])
                    plan["comparisons_json"].remove(proposal)
                    self.assertIn("reasoning:missing_signed_test_feasibility", judge.evaluate(plan)["failures"])

    def test_catches_future_citation_and_wrong_metric(self):
        with RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            future = copy.deepcopy(self.sample)
            future["evidence_refs_json"].append({"source_id": "secondary-report_05", "detail": "late"})
            self.assertIn("evidence:unknown_or_after_cutoff_reference", judge.evaluate(future)["failures"])
            wrong = copy.deepcopy(self.sample)
            wrong["decision_metrics_json"][0]["primary"]["value"] = 999
            self.assertIn("metrics:primary_value", judge.evaluate(wrong)["failures"])
            bad_window = copy.deepcopy(self.sample)
            bad_window["creative_recommendations_json"][0]["reference"] = "99:00–99:01"
            self.assertIn("creative:video_window", judge.evaluate(bad_window)["failures"])

    def test_catches_ineligible_pair_and_secondary_breach(self):
        with RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            bad_scope = copy.deepcopy(self.sample)
            bad_scope["allocations_json"][0]["scope"]["scope_id"] = "scope_missing"
            self.assertIn("decision:ineligible_pair", judge.evaluate(bad_scope)["failures"])
            bad_secondary = copy.deepcopy(self.sample)
            bad_secondary["allocations_json"][0]["scope"]["scope_id"] = "scope_110"
            self.assertIn("decision:unconfirmed_or_secondary_breach", judge.evaluate(bad_secondary)["failures"])
            dominated = copy.deepcopy(self.sample)
            dominated["allocations_json"] = [copy.deepcopy(self.sample["allocations_json"][1])]
            dominated["unallocated_budget_usd"] = 125
            self.assertIn("decision:better_supported_pair_unfunded", judge.evaluate(dominated)["warnings"])

    def test_catches_over_budget_test_and_false_arm(self):
        with RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            bad_test = copy.deepcopy(self.sample)
            proposed = next(c for c in bad_test["comparisons_json"] if c["status"] == "proposed")
            proposed.update({"estimated_cost_usd": 1000, "available_for_test_usd": 15,
                             "fits_budget": True})
            self.assertIn("reasoning:test_budget", judge.evaluate(bad_test)["failures"])
            bad_arm = copy.deepcopy(self.sample)
            bad_arm["comparisons_json"][0]["arm_results"][0]["confirmed_outcomes"] = 999
            self.assertIn("reasoning:comparison_result", judge.evaluate(bad_arm)["failures"])
            false_credit = copy.deepcopy(self.sample)
            false_credit["comparisons_json"][0]["isolated_element"] = "ad copy"
            false_credit["comparisons_json"][0]["varied"] = ["ad copy"]
            self.assertIn("reasoning:false_element_attribution", judge.evaluate(false_credit)["failures"])

    def test_zero_budget_and_output_coverage(self):
        with RawEvaluator(DATASET, "sample_marketing_requests.csv") as judge:
            judge.requests["case_01"]["budget_usd"] = "0"
            plan = copy.deepcopy(self.sample)
            plan["allocations_json"] = []
            plan["unallocated_budget_usd"] = 0
            self.assertNotIn("decision:budget_reconciliation", judge.evaluate(plan)["failures"])
        contents = io.StringIO()
        writer = csv.DictWriter(contents, fieldnames=("case_id", "allocations_json"))
        writer.writeheader()
        writer.writerow({"case_id": "case_01", "allocations_json": "{}"})
        with patch.object(Path, "open", return_value=io.StringIO(contents.getvalue())):
            errors = validate_output_csv(Path("unused.csv"), {"case_01", "case_02"})
        self.assertIn("header", errors)
        self.assertIn("case_coverage", errors)
        self.assertIn("case_01:allocations_json:shape", errors)

    def test_usage_aggregates_actual_events(self):
        summary = aggregate([
            {"provider": "example", "model": "m1", "input_tokens": 100,
             "output_tokens": 20, "cost_usd": "0.004"},
            {"provider": "example", "model": "m1", "input_tokens": 40,
             "output_tokens": 10, "cost_usd": "0.002"},
        ], 2)
        self.assertEqual(summary["totals"]["tokens"], 170)
        self.assertEqual(summary["totals"]["average_tokens_per_request"], 85)
        self.assertEqual(str(summary["totals"]["cost_usd"]), "0.006")

    def test_catches_test_price_that_disagrees_with_signed_quote(self):
        with EvidenceRepository(DATASET) as agent, RawEvaluator(DATASET) as judge:
            plan = complete_plan(agent.get_case("case_91"), agent.dataset)
            proposed = next(c for c in plan["comparisons_json"] if c["status"] == "proposed")
            proposed["media_per_arm_usd"] = 10
            proposed["estimated_cost_usd"] = 20
            self.assertIn("reasoning:test_quote", judge.evaluate(plan)["failures"])


if __name__ == "__main__":
    unittest.main()
