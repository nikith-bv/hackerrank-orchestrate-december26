"""Focused contract checks for the Step 1 evidence layer."""

import unittest

from evidence import DATASET, EvidenceRepository, _visible_snapshots


class EvidenceTests(unittest.TestCase):
    def test_cutoff_restatement_and_pending_count(self):
        rows = [
            {"report_id": "r1", "delivery_id": "d", "metric": "rate", "reported_on": "2026-06-05",
             "settles_on": "2026-06-08", "numerator": None, "denominator": 28},
            {"report_id": "r2", "delivery_id": "d", "metric": "rate", "reported_on": "2026-06-08",
             "settles_on": None, "numerator": 0, "denominator": 28},
        ]
        key = ("delivery_id", "metric")
        before = _visible_snapshots(rows, key, "2026-06-05", ("numerator", "denominator"))
        after = _visible_snapshots(rows, key, "2026-06-08", ("numerator", "denominator"))
        self.assertEqual((before[0]["report_id"], before[0]["status"], before[0]["numerator"]),
                         ("r1", "pending", None))
        self.assertEqual((after[0]["report_id"], after[0]["status"], after[0]["numerator"]),
                         ("r2", "confirmed", 0))

    def test_sample_starbucks_visible_snapshot_and_comparison(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            case = repository.get_case("case_01")
        self.assertEqual(case["request"]["as_of"], "2026-06-05")
        self.assertEqual(case["brief"]["campaign_id"], "campaign_03")
        self.assertEqual({row["comparison_id"] for row in case["comparisons"]}, {"ab-test_01"})
        seattle = next(scope for scope in case["scopes"] if scope["scope_id"] == "scope_29")
        text = next(d for d in seattle["deliveries"] if d["ad_id"] == "ad_12")
        self.assertEqual(text["secondary_reports"][0]["report_id"], "secondary-report_04")
        self.assertEqual(text["secondary_reports"][0]["status"], "pending")
        self.assertIsNone(text["secondary_reports"][0]["numerator"])
        self.assertEqual({d["ad"]["ad_source"] for d in seattle["deliveries"]}, {"campaign"})

    def test_ineligible_scope_is_retained_for_explanation(self):
        with EvidenceRepository(DATASET, "sample_marketing_requests.csv") as repository:
            case = repository.get_case("case_02")
        self.assertTrue(any(scope["eligible"] == 0 and scope["deliveries"] for scope in case["scopes"]))

    def test_all_scored_cases_respect_temporal_boundary(self):
        with EvidenceRepository(DATASET) as repository:
            self.assertEqual(len(repository.requests), 500)
            for case_id in repository.requests:
                pack = repository.get_case(case_id)
                cutoff = pack["request"]["as_of"]
                for scope in pack["scopes"]:
                    for limit in scope["ad_limits"]:
                        self.assertLessEqual(limit["reported_on"], cutoff)
                        self.assertLessEqual(limit["effective_on"], cutoff)
                    for delivery in scope["deliveries"]:
                        self.assertLessEqual(delivery["delivery_date"], cutoff)
                        for field in ("outcome_reports", "secondary_reports", "video_segments"):
                            for record in delivery[field]:
                                self.assertLessEqual(record["reported_on"], cutoff)
                for record in pack["comparisons"]:
                    self.assertLessEqual(record["reported_on"], cutoff)

    def test_source_integrity_audit(self):
        with EvidenceRepository(DATASET) as repository:
            audit = repository.audit()
        self.assertEqual(audit["missing_briefs"], [])
        self.assertEqual(audit["deliveries_without_scope"], [])
        self.assertEqual(audit["deliveries_without_ad"], [])
        self.assertEqual(audit["invalid_delivery_counts"], [])
        self.assertTrue(all(not ids for ids in audit["reports_without_delivery"].values()))
        for field in ("comparisons_without_delivery", "segments_without_delivery",
                      "limits_without_scope_or_ad", "invalid_outcome_counts",
                      "invalid_secondary_counts", "invalid_video_segments"):
            self.assertEqual(audit[field], [], field)


if __name__ == "__main__":
    unittest.main()
