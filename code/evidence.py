"""Case-scoped, cutoff-safe retrieval for the campaign allocation agent.

This module deliberately does not calculate metrics or allocate money. It returns
the records and their source IDs needed by the later decision and evaluation layers.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path


DATASET = Path(__file__).resolve().parents[1] / "dataset"
REQUEST_COLUMNS = (
    "case_id", "campaign_id", "question", "as_of", "decision_deadline",
    "budget_usd", "objective", "success_event", "outcome_value_usd",
    "incentive_cost_usd", "secondary_metric", "secondary_operator",
    "secondary_limit_pct",
)
TABLE_COLUMNS = {
    "case_scopes.sqlite": {"case_scopes": ("scope_id", "case_id", "eligible", "max_spend_usd")},
    "ad_limits.sqlite": {"ad_limits": ("limit_id", "scope_id", "ad_id", "max_spend_usd", "remaining_capacity", "effective_on", "reported_on")},
    "ads.sqlite": {"ads": ("ad_id", "campaign_id", "ad_copy", "cta", "media_path", "ad_source")},
    "delivery_report.sqlite": {"delivery_report": ("delivery_id", "scope_id", "delivery_date", "spend_usd", "ad_id")},
    "outcome_reports.sqlite": {"outcome_reports": ("report_id", "delivery_id", "event", "stage", "count", "reported_on", "settles_on")},
    "secondary_reports.sqlite": {"secondary_reports": ("report_id", "delivery_id", "metric", "numerator", "denominator", "reported_on", "settles_on")},
    "ab_tests.sqlite": {"ab_tests": ("comparison_id", "arm_id", "delivery_id", "reported_on")},
    "video_segment_metrics.sqlite": {"video_segment_metrics": ("segment_report_id", "delivery_id", "segment_start_ms", "segment_end_ms", "reported_on")},
}


def _rows(connection: sqlite3.Connection, query: str, args: tuple = ()) -> list[dict]:
    return [dict(row) for row in connection.execute(query, args)]


def _placeholders(values: list[str]) -> str:
    return ",".join("?" for _ in values)


def _visible_snapshots(rows: list[dict], key_fields: tuple[str, ...], cutoff: str,
                       value_fields: tuple[str, ...]) -> list[dict]:
    """Pick the latest published snapshot per measurement, retaining pending nulls."""
    latest = {}
    for row in rows:
        if row["reported_on"] > cutoff:
            continue
        key = tuple(row[field] for field in key_fields)
        if key not in latest or (row["reported_on"], row["report_id"]) > (
            latest[key]["reported_on"], latest[key]["report_id"]
        ):
            latest[key] = row
    result = []
    for row in latest.values():
        record = dict(row)
        record["status"] = (
            "pending" if (record["settles_on"] and record["settles_on"] > cutoff)
            or any(record[field] is None for field in value_fields)
            else "confirmed"
        )
        result.append(record)
    return sorted(result, key=lambda row: tuple(str(row[field]) for field in key_fields))


class EvidenceRepository:
    """Read-only tools for case requests, briefs, scoped delivery, and reports."""

    def __init__(self, dataset: Path = DATASET, requests_file: str = "marketing_requests.csv"):
        self.dataset = Path(dataset)
        self.connections = {}
        for filename, tables in TABLE_COLUMNS.items():
            path = self.dataset / filename
            if not path.is_file():
                raise FileNotFoundError(path)
            connection = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            for table, required in tables.items():
                actual = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                missing = set(required) - actual
                if missing:
                    raise ValueError(f"{filename}:{table} missing columns {sorted(missing)}")
            self.connections[filename] = connection

        request_path = self.dataset / requests_file
        with request_path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != REQUEST_COLUMNS:
                raise ValueError(f"Unexpected request header in {request_path}")
            self.requests = {}
            for row in reader:
                case_id = row["case_id"]
                if not case_id or case_id in self.requests:
                    raise ValueError(f"Missing or duplicate case_id: {case_id!r}")
                for field in ("campaign_id", "question", "as_of", "budget_usd",
                              "objective", "success_event", "secondary_metric",
                              "secondary_operator", "secondary_limit_pct"):
                    if not row[field]:
                        raise ValueError(f"{case_id}: missing {field}")
                date.fromisoformat(row["as_of"])
                if row["decision_deadline"]:
                    date.fromisoformat(row["decision_deadline"])
                for field in ("budget_usd", "outcome_value_usd", "incentive_cost_usd",
                              "secondary_limit_pct"):
                    row[field] = float(row[field]) if row[field] else None
                if row["budget_usd"] < 0:
                    raise ValueError(f"{case_id}: negative budget")
                self.requests[case_id] = row
        self.brief_paths = self._brief_index()

    def close(self) -> None:
        for connection in self.connections.values():
            connection.close()

    def __enter__(self) -> EvidenceRepository:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _brief_index(self) -> dict[str, Path]:
        found = {}
        for path in (self.dataset / "campaign_briefs").glob("*.md"):
            text = path.read_text(encoding="utf-8")
            match = re.search(r"\*\*Campaign ID\*\*\s*`(campaign_\d+)`", text)
            if match:
                if match.group(1) in found:
                    raise ValueError(f"Duplicate brief for {match.group(1)}")
                found[match.group(1)] = path
        return found

    def get_request(self, case_id: str) -> dict:
        return dict(self.requests[case_id])

    def get_brief(self, campaign_id: str) -> dict:
        path = self.brief_paths[campaign_id]
        return {"campaign_id": campaign_id, "source_id": str(path.relative_to(self.dataset)).replace("\\", "/"),
                "text": path.read_text(encoding="utf-8")}

    def get_case(self, case_id: str) -> dict:
        request = self.get_request(case_id)
        cutoff = request["as_of"]
        scope_rows = _rows(self.connections["case_scopes.sqlite"],
                           "SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", (case_id,))
        if not scope_rows:
            raise ValueError(f"{case_id}: no scopes")
        scope_ids = [row["scope_id"] for row in scope_rows]
        deliveries = _rows(self.connections["delivery_report.sqlite"],
                           f"SELECT * FROM delivery_report WHERE scope_id IN ({_placeholders(scope_ids)}) "
                           "AND delivery_date<=? ORDER BY delivery_id", (*scope_ids, cutoff))
        delivery_ids = [row["delivery_id"] for row in deliveries]
        ad_ids = sorted({row["ad_id"] for row in deliveries})
        ads = {}
        if ad_ids:
            ads = {row["ad_id"]: row for row in _rows(
                self.connections["ads.sqlite"],
                f"SELECT * FROM ads WHERE ad_id IN ({_placeholders(ad_ids)})", tuple(ad_ids))}

        outcomes, secondaries, segments = defaultdict(list), defaultdict(list), defaultdict(list)
        comparison_rows = []
        if delivery_ids:
            marks = _placeholders(delivery_ids)
            outcome_rows = _rows(self.connections["outcome_reports.sqlite"],
                                 f"SELECT * FROM outcome_reports WHERE delivery_id IN ({marks}) AND reported_on<=?",
                                 (*delivery_ids, cutoff))
            secondary_rows = _rows(self.connections["secondary_reports.sqlite"],
                                   f"SELECT * FROM secondary_reports WHERE delivery_id IN ({marks}) AND reported_on<=?",
                                   (*delivery_ids, cutoff))
            for row in _visible_snapshots(outcome_rows, ("delivery_id", "event", "stage"),
                                          cutoff, ("count",)):
                outcomes[row["delivery_id"]].append(row)
            for row in _visible_snapshots(secondary_rows, ("delivery_id", "metric"),
                                          cutoff, ("numerator", "denominator")):
                secondaries[row["delivery_id"]].append(row)
            for row in _rows(self.connections["video_segment_metrics.sqlite"],
                             f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({marks}) "
                             "AND reported_on<=? ORDER BY delivery_id,segment_start_ms",
                             (*delivery_ids, cutoff)):
                segments[row["delivery_id"]].append(row)
            comparison_ids = [row["comparison_id"] for row in _rows(
                self.connections["ab_tests.sqlite"],
                f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({marks}) "
                "AND reported_on<=?", (*delivery_ids, cutoff))]
            if comparison_ids:
                comparison_rows = _rows(self.connections["ab_tests.sqlite"],
                                        f"SELECT * FROM ab_tests WHERE comparison_id IN "
                                        f"({_placeholders(comparison_ids)}) AND delivery_id IN ({marks}) "
                                        "AND reported_on<=? ORDER BY comparison_id,arm_id,delivery_id",
                                        (*comparison_ids, *delivery_ids, cutoff))

        limit_rows = _rows(self.connections["ad_limits.sqlite"],
                           f"SELECT * FROM ad_limits WHERE scope_id IN ({_placeholders(scope_ids)}) "
                           "AND reported_on<=? AND effective_on<=? ORDER BY scope_id,ad_id,reported_on,limit_id",
                           (*scope_ids, cutoff, cutoff))
        latest_limits = {}
        for row in limit_rows:
            latest_limits[(row["scope_id"], row["ad_id"])] = row
        limits_by_scope = defaultdict(list)
        for row in latest_limits.values():
            limits_by_scope[row["scope_id"]].append(row)

        delivery_by_scope = defaultdict(list)
        warnings = []
        for row in deliveries:
            ad = ads.get(row["ad_id"])
            if ad is None:
                warnings.append(f"{row['delivery_id']}: missing catalog ad {row['ad_id']}")
            delivery_by_scope[row["scope_id"]].append({
                **row, "ad": ad, "outcome_reports": outcomes[row["delivery_id"]],
                "secondary_reports": secondaries[row["delivery_id"]],
                "video_segments": segments[row["delivery_id"]],
            })
        return {
            "request": request,
            "brief": self.get_brief(request["campaign_id"]),
            "scopes": [{**row, "deliveries": delivery_by_scope[row["scope_id"]],
                        "ad_limits": limits_by_scope[row["scope_id"]]} for row in scope_rows],
            "comparisons": comparison_rows,
            "warnings": warnings,
        }

    def audit(self) -> dict:
        """Report source-data defects without hiding records from individual cases."""
        scopes = self.connections["case_scopes.sqlite"]
        deliveries = self.connections["delivery_report.sqlite"]
        ads = self.connections["ads.sqlite"]
        delivery_rows = _rows(deliveries, "SELECT * FROM delivery_report")
        known_scopes = {row[0] for row in scopes.execute("SELECT scope_id FROM case_scopes")}
        known_ads = {row[0] for row in ads.execute("SELECT ad_id FROM ads")}
        known_deliveries = {row["delivery_id"] for row in delivery_rows}
        outcome_rows = _rows(self.connections["outcome_reports.sqlite"], "SELECT * FROM outcome_reports")
        secondary_rows = _rows(self.connections["secondary_reports.sqlite"], "SELECT * FROM secondary_reports")
        segment_rows = _rows(self.connections["video_segment_metrics.sqlite"], "SELECT * FROM video_segment_metrics")
        comparison_rows = _rows(self.connections["ab_tests.sqlite"], "SELECT * FROM ab_tests")
        limit_rows = _rows(self.connections["ad_limits.sqlite"], "SELECT * FROM ad_limits")
        return {
            "requests": len(self.requests),
            "missing_briefs": sorted({r["campaign_id"] for r in self.requests.values()} - self.brief_paths.keys()),
            "deliveries_without_scope": sorted(r["delivery_id"] for r in delivery_rows if r["scope_id"] not in known_scopes),
            "deliveries_without_ad": sorted(r["delivery_id"] for r in delivery_rows if r["ad_id"] not in known_ads),
            "reports_without_delivery": {
                filename: sorted(row["report_id"] for row in rows
                                 if row["delivery_id"] not in known_deliveries)
                for filename, rows in (("outcome_reports.sqlite", outcome_rows),
                                       ("secondary_reports.sqlite", secondary_rows))
            },
            "comparisons_without_delivery": sorted(r["comparison_id"] for r in comparison_rows
                                                   if r["delivery_id"] not in known_deliveries),
            "segments_without_delivery": sorted(r["segment_report_id"] for r in segment_rows
                                                if r["delivery_id"] not in known_deliveries),
            "limits_without_scope_or_ad": sorted(r["limit_id"] for r in limit_rows
                                                 if r["scope_id"] not in known_scopes or r["ad_id"] not in known_ads),
            "invalid_delivery_counts": sorted(r["delivery_id"] for r in delivery_rows
                                              if r["spend_usd"] < 0 or r["impressions"] < 0
                                              or r["clicks"] < 0 or r["clicks"] > r["impressions"]),
            "invalid_outcome_counts": sorted(r["report_id"] for r in outcome_rows
                                             if r["count"] is not None and r["count"] < 0),
            "invalid_secondary_counts": sorted(r["report_id"] for r in secondary_rows
                                               if (r["denominator"] is not None and r["denominator"] < 0)
                                               or (r["numerator"] is not None and r["numerator"] < 0)
                                               or (r["numerator"] is not None and r["denominator"] is not None
                                                   and r["numerator"] > r["denominator"])),
            "invalid_video_segments": sorted(r["segment_report_id"] for r in segment_rows
                                             if r["segment_start_ms"] < 0
                                             or r["segment_end_ms"] <= r["segment_start_ms"]),
        }


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Inspect cutoff-safe evidence for a scored case")
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--requests", default="marketing_requests.csv",
                        help="request CSV in the dataset directory")
    parser.add_argument("--case", help="case_id to inspect")
    parser.add_argument("--audit", action="store_true", help="check source joins and basic data quality")
    args = parser.parse_args()
    if not args.case and not args.audit:
        parser.error("provide --case or --audit")
    with EvidenceRepository(args.dataset, args.requests) as repository:
        result = repository.audit() if args.audit else repository.get_case(args.case)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
