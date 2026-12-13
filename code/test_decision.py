"""Regression and adversarial checks for metrics, allocation, and G1–G5."""

import copy
import csv
import json
import unittest

from decision import allocate, build_candidates, check_guardrails
from evidence import DATASET, EvidenceRepository


class DecisionTests(unittest.TestCase):
    def test_all_worked_allocations_match(self):
        with (DATASET / "sample_output.csv").open(encoding="utf-8", newline="") as stream:
            worked = {row["case_id"]: row for row in csv.DictReader(stream)}
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            self.assertEqual(set(worked), set(repository.requests))
            for case_id in worked:
                with self.subTest(case_id=case_id):
                    plan = allocate(repository.get_case(case_id))
                    expected = json.loads(worked[case_id]["allocations_json"])
                    self.assertEqual({(r["ad_variant_id"], r["scope"]["scope_id"]): r["allocation_usd"]
                                      for r in plan["allocations"]},
                                     {(r["ad_variant_id"], r["scope"]["scope_id"]): r["allocation_usd"]
                                      for r in expected})
                    self.assertAlmostEqual(plan["unallocated_budget_usd"],
                                           float(worked[case_id]["unallocated_budget_usd"]))
                    self.assertTrue(all(plan["guardrails"].values()))

    def test_pending_is_not_zero_or_fundable(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            pack = repository.get_case("case_01")
        candidates = build_candidates(pack)
        seattle_text = next(c for c in candidates if c["scope_id"] == "scope_29"
                            and c["ad_variant_id"] == "ad_12")
        self.assertEqual(seattle_text["secondary"]["status"], "pending")
        self.assertIsNone(seattle_text["secondary"]["value"])
        self.assertIsNone(seattle_text["secondary"]["meets_limit"])
        self.assertFalse(seattle_text["fundable"])
        boston_text = next(c for c in candidates if c["scope_id"] == "scope_110"
                           and c["ad_variant_id"] == "ad_12")
        self.assertTrue(boston_text["fundable"])
        self.assertEqual(boston_text["cost_per_outcome_usd"], 9.0)
        self.assertEqual(boston_text["cap_usd"], 55.0)
        self.assertGreater(boston_text["secondary"]["confidence_interval_95_pct"][1], 10)

    def test_signed_terms_and_full_reservation(self):
        with EvidenceRepository(DATASET) as repository:
            signed = repository.get_case("case_532")
            reservation = repository.get_case("case_282")
        self.assertEqual(allocate(signed)["allocations"][0]["ad_variant_id"], "ad_11")
        plan = allocate(reservation)
        self.assertEqual(len(plan["allocations"]), 1)
        self.assertEqual(plan["allocations"][0]["ad_variant_id"], "ad_34")
        self.assertGreater(next(c["projected_net_value_at_cap_usd"] for c in plan["candidates"]
                                if c["ad_variant_id"] == "ad_34"), 0)

    def test_capacity_and_secondary_floor(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            sample = repository.get_case("case_01")
        boston = next(s for s in sample["scopes"] if s["scope_id"] == "scope_110")
        boston["ad_limits"][0]["remaining_capacity"] = 2
        candidate = next(c for c in build_candidates(sample) if c["scope_id"] == "scope_110"
                         and c["ad_variant_id"] == "ad_12")
        self.assertEqual(candidate["cap_usd"], 18.0)
        self.assertTrue(all(allocate(sample)["guardrails"].values()))

        with EvidenceRepository(DATASET) as repository:
            floor_case = repository.get_case("case_76")
        self.assertEqual(floor_case["request"]["secondary_operator"], ">=")
        for candidate in build_candidates(floor_case):
            secondary = candidate["secondary"]
            if secondary["meets_limit"] is not None:
                self.assertEqual(secondary["meets_limit"],
                                 secondary["value"] >= secondary["limit"])

    def test_guardrails_recompute_from_evidence(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            pack = repository.get_case("case_01")
        plan = allocate(pack)
        over_cap = copy.deepcopy(plan)
        over_cap["allocations"][0]["allocation_usd"] = 200
        over_cap["candidates"][0]["cap_usd"] = 999
        self.assertFalse(check_guardrails(pack, over_cap)["G3_caps"])
        self.assertFalse(check_guardrails(pack, over_cap)["G4_budget"])

        bad_secondary = copy.deepcopy(plan)
        bad_secondary["allocations"] = [{"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"},
                                         "allocation_usd": 70}]
        bad_secondary["unallocated_budget_usd"] = 110
        self.assertFalse(check_guardrails(pack, bad_secondary)["G5_secondary"])

        future = copy.deepcopy(pack)
        future["scopes"][0]["deliveries"][0]["secondary_reports"][0]["reported_on"] = "2026-06-08"
        self.assertFalse(check_guardrails(future, plan)["G1_cutoff"])

    def test_every_scored_plan_passes_hard_guards(self):
        with EvidenceRepository(DATASET) as repository:
            self.assertEqual(len(repository.requests), 500)
            for case_id in repository.requests:
                with self.subTest(case_id=case_id):
                    plan = allocate(repository.get_case(case_id))
                    self.assertTrue(all(plan["guardrails"].values()))


if __name__ == "__main__":
    unittest.main()
