"""Independent, read-only evaluator for campaign plans.

This module opens the source CSV/SQLite files itself. It does not import the
agent's evidence, metric, allocation, comparison, or guardrail code.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import struct
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from evaluation.visual_verify import visual_claim

DATASET = Path(__file__).resolve().parents[2] / "dataset"
JSON_FIELDS = ("allocations_json", "decision_metrics_json",
               "creative_recommendations_json", "comparisons_json", "evidence_refs_json")
OUTPUT_FIELDS = ("case_id", "allocations_json", "unallocated_budget_usd",
                 "decision_metrics_json", "creative_recommendations_json",
                 "comparisons_json", "evidence_refs_json", "rationale")
DATABASES = {
    "scopes": "case_scopes.sqlite", "limits": "ad_limits.sqlite",
    "ads": "ads.sqlite", "delivery": "delivery_report.sqlite",
    "outcome": "outcome_reports.sqlite", "secondary": "secondary_reports.sqlite",
    "comparisons": "ab_tests.sqlite", "segments": "video_segment_metrics.sqlite",
}


def _decimal(value: object) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("invalid amount")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid amount") from exc
    if not result.is_finite():
        raise ValueError("non-finite amount")
    return result


def _near(actual: object, expected: object, tolerance: str = "0.011") -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    try:
        return abs(_decimal(actual) - _decimal(expected)) <= Decimal(tolerance)
    except ValueError:
        return False


def _select(connection: sqlite3.Connection, sql: str, arguments: tuple = ()) -> list[dict]:
    return [dict(row) for row in connection.execute(sql, arguments)]


def _latest(rows: list[dict], keys: tuple[str, ...]) -> list[dict]:
    selected = {}
    for row in rows:
        key = tuple(row[name] for name in keys)
        if key not in selected or (row["reported_on"], row["report_id"]) > (
                selected[key]["reported_on"], selected[key]["report_id"]):
            selected[key] = row
    return list(selected.values())


def _mp4_duration(path: Path) -> float | None:
    """Read a video's movie header without using the agent's media parser."""
    try:
        with path.open("rb") as stream:
            end = path.stat().st_size
            while stream.tell() + 8 <= end:
                begin = stream.tell()
                size, kind = struct.unpack(">I4s", stream.read(8))
                if size == 1:
                    size = struct.unpack(">Q", stream.read(8))[0]
                    header = 16
                else:
                    header = 8
                if size < header or begin + size > end:
                    return None
                if kind == b"moov":
                    movie_end = begin + size
                    while stream.tell() + 8 <= movie_end:
                        child_begin = stream.tell()
                        child_size, child_kind = struct.unpack(">I4s", stream.read(8))
                        if child_kind == b"mvhd":
                            version = stream.read(1)[0]
                            stream.read(3)
                            stream.read(8 if version == 0 else 16)
                            if version == 0:
                                timescale, duration = struct.unpack(">II", stream.read(8))
                            elif version == 1:
                                timescale, duration = struct.unpack(">IQ", stream.read(12))
                            else:
                                return None
                            return duration / timescale if timescale else None
                        if child_size < 8:
                            return None
                        stream.seek(child_begin + child_size)
                stream.seek(begin + size)
    except (OSError, IndexError, struct.error):
        return None
    return None


def _video_bounds(value: object) -> tuple[float, float] | None:
    if not isinstance(value, str):
        return None
    found = re.fullmatch(r"(\d{2}):(\d{2}(?:\.\d+)?)\s*[–-]\s*(\d{2}):(\d{2}(?:\.\d+)?)", value)
    if not found:
        return None
    return (60 * int(found.group(1)) + float(found.group(2)),
            60 * int(found.group(3)) + float(found.group(4)))


def _named_date(text: str, year: str) -> date | None:
    terms = ("January|February|March|April|May|June|July|August|September|October|November|December")
    match = re.search(rf"\b(?:20\d\d-\d\d-\d\d|(?:{terms}) \d{{1,2}})\b", text, re.I)
    if not match:
        return None
    value = match[0]
    return date.fromisoformat(value) if "-" in value else datetime.strptime(f"{value} {year}", "%B %d %Y").date()


def _readout_date(request: dict) -> date | None:
    return _named_date(request["question"], request["as_of"][:4]) or (
        date.fromisoformat(request["decision_deadline"]) if request["decision_deadline"] else None
    )


def _expected_signed_slots(note: str, request: dict, balance: Decimal) -> dict[str, dict]:
    """Reconstruct timing and pricing from the raw note and the CSV balance."""
    start = _named_date(note, request["as_of"][:4])
    deadline = _readout_date(request)
    review = re.search(r"allow (\w+)(?: more)? days? after delivery", note, re.I)[1].lower()
    review_days = int(review) if review.isdecimal() else {"one": 1, "two": 2, "three": 3}[review]
    quotes = re.split(r"\b(Standard|Accelerated) costs ", note, flags=re.I)
    terms = {}
    if len(quotes) > 1:
        for name, section in zip(quotes[1::2], quotes[2::2]):
            cost = _decimal(re.match(r"\$([\d.]+) total", section)[1])
            required = int(re.search(r"\bneeds (\d+)", section)[1])
            inventory = int(re.search(r"\bhas (\d+)", section)[1])
            per_day = int(re.search(r"\b(\d+) per arm per day", section)[1])
            terms[name.lower()] = cost, required, inventory, per_day
    else:
        arm = _decimal(re.search(r"\$([\d.]+) (?:for each|per) arm", note)[1])
        fee = re.search(r"setup is \$([\d.]+) once", note, re.I)
        cost = arm + arm + (_decimal(fee[1]) if fee else Decimal(0))
        required = int(re.search(r"\b(?:book|takes) (\d+)", note, re.I)[1])
        inventory = int(re.search(r"(\d+) available per arm", note, re.I)[1])
        per_day = int(re.search(r"(\d+) (?:per arm each day|assigned per arm per day)", note, re.I)[1])
        terms["single"] = cost, required, inventory, per_day
    slots = {}
    for name, (cost, required, inventory, per_day) in terms.items():
        full_days, remainder = divmod(required, per_day)
        days = full_days + bool(remainder)
        result = start + timedelta(days=days + review_days)
        slots[name] = {"estimated_cost_usd": cost, "required_per_arm": required,
                       "available_per_arm": inventory, "delivery_days": days,
                       "review_days": review_days, "result_date": result.isoformat(),
                       "fits_budget": balance >= cost, "fits_inventory": inventory >= required,
                       "fits_deadline": result <= deadline if deadline else None}
    return slots


def _matches_schedule(actual: dict, expected: dict) -> bool:
    return all((_near(actual.get(key), value, "0.001") if key == "estimated_cost_usd"
                else actual.get(key) is value if isinstance(value, (bool, type(None)))
                else type(actual.get(key)) is type(value) and actual[key] == value)
               for key, value in expected.items())


class RawEvaluator:
    """Reconstruct expected evidence and metrics without an agent evidence pack."""

    def __init__(self, dataset: Path = DATASET,
                 requests_file: str = "marketing_requests.csv") -> None:
        self.dataset = Path(dataset)
        self.connections = {}
        for name, filename in DATABASES.items():
            path = self.dataset / filename
            connection = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            self.connections[name] = connection
        with (self.dataset / requests_file).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            self.requests = {row["case_id"]: row for row in reader}
        self.visual_results: dict[str, dict] = {}

    def close(self) -> None:
        for connection in self.connections.values():
            connection.close()

    def __enter__(self) -> RawEvaluator:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _case(self, case_id: str) -> dict:
        request = self.requests[case_id]
        cutoff = request["as_of"]
        scopes = _select(self.connections["scopes"],
                         "SELECT * FROM case_scopes WHERE case_id=?", (case_id,))
        ids = [s["scope_id"] for s in scopes]
        if not ids:
            raise ValueError(f"{case_id}: no scopes")
        slots = ",".join("?" for _ in ids)
        deliveries = _select(self.connections["delivery"],
                             f"SELECT * FROM delivery_report WHERE scope_id IN ({slots}) "
                             "AND delivery_date<=?", (*ids, cutoff))
        delivery_ids = [d["delivery_id"] for d in deliveries]
        ads = {a["ad_id"]: a for a in _select(self.connections["ads"], "SELECT * FROM ads")}
        for d in deliveries:
            d["ad"] = ads.get(d["ad_id"])
        outcomes, secondaries, comparisons, segments = [], [], [], []
        if delivery_ids:
            marks = ",".join("?" for _ in delivery_ids)
            outcomes = _latest(_select(self.connections["outcome"],
                f"SELECT * FROM outcome_reports WHERE delivery_id IN ({marks}) AND reported_on<=?",
                (*delivery_ids, cutoff)), ("delivery_id", "event", "stage"))
            secondaries = _latest(_select(self.connections["secondary"],
                f"SELECT * FROM secondary_reports WHERE delivery_id IN ({marks}) AND reported_on<=?",
                (*delivery_ids, cutoff)), ("delivery_id", "metric"))
            comparisons = _select(self.connections["comparisons"],
                f"SELECT * FROM ab_tests WHERE delivery_id IN ({marks}) AND reported_on<=?",
                (*delivery_ids, cutoff))
            segments = _select(self.connections["segments"],
                f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({marks}) AND reported_on<=?",
                (*delivery_ids, cutoff))
        limits = _select(self.connections["limits"],
                         f"SELECT * FROM ad_limits WHERE scope_id IN ({slots}) "
                         "AND reported_on<=? AND effective_on<=? ORDER BY reported_on,limit_id",
                         (*ids, cutoff, cutoff))
        current_limits = {(row["scope_id"], row["ad_id"]): row for row in limits}
        refs = {case_id, *(s["scope_id"] for s in scopes),
                *(d["delivery_id"] for d in deliveries),
                *(d["ad_id"] for d in deliveries),
                *(r["report_id"] for r in outcomes + secondaries),
                *(r["comparison_id"] for r in comparisons),
                *(r["segment_report_id"] for r in segments),
                *(r["limit_id"] for r in current_limits.values())}
        for path in (self.dataset / "campaign_briefs").glob("*.md"):
            if f"`{request['campaign_id']}`" in path.read_text(encoding="utf-8"):
                refs.add(path.relative_to(self.dataset).as_posix())
                break
        return {"request": request, "scopes": scopes, "deliveries": deliveries,
                "outcomes": outcomes, "secondaries": secondaries,
                "comparisons": comparisons, "segments": segments,
                "limits": current_limits, "refs": refs}

    def _visible_peer_ref(self, source_id: str, cutoff: str) -> bool:
        """Allow cited peer catalog/delivery records outside the client's scopes."""
        if source_id.startswith("ad_"):
            rows = _select(self.connections["ads"],
                           "SELECT ad_source FROM ads WHERE ad_id=?", (source_id,))
            return bool(rows and rows[0]["ad_source"] == "peer")
        if source_id.startswith("delivery_"):
            rows = _select(self.connections["delivery"],
                           "SELECT ad_id,delivery_date FROM delivery_report WHERE delivery_id=?",
                           (source_id,))
            if rows and rows[0]["delivery_date"] <= cutoff:
                return self._visible_peer_ref(rows[0]["ad_id"], cutoff)
        return False

    @staticmethod
    def _raw_design_changes(data: dict, arms: dict[str, list[str]]) -> set[str]:
        deliveries = {d["delivery_id"]: d for d in data["deliveries"]}
        scopes = {s["scope_id"]: s for s in data["scopes"]}
        selected = [deliveries[key] for members in arms.values() for key in members]
        dimensions = {
            "ad copy": {d["ad"]["ad_copy"] if d["ad"] else None for d in selected},
            "CTA": {d["ad"]["cta"] if d["ad"] else None for d in selected},
            "media asset": {d["ad"]["media_path"] if d["ad"] else None for d in selected},
            "audience": {scopes[d["scope_id"]]["audience"] for d in selected},
            "placement": {(scopes[d["scope_id"]]["platform"], scopes[d["scope_id"]]["channel"])
                          for d in selected},
            "language setting": {scopes[d["scope_id"]]["language"] for d in selected},
            "delivery date": {d["delivery_date"] for d in selected},
        }
        changes = {name for name, values in dimensions.items() if len(values) > 1}
        windows = {d["delivery_id"]: tuple(sorted((s["segment_start_ms"], s["segment_end_ms"])
                   for s in data["segments"] if s["delivery_id"] == d["delivery_id"])) for d in selected}
        if len(set(windows.values())) > 1:
            changes.add("video playback window")
        arm_spend = {arm_id: sum(_decimal(deliveries[key]["spend_usd"]) for key in members)
                     for arm_id, members in arms.items()}
        if len(set(arm_spend.values())) > 1:
            changes.add("arm spend")
        return changes

    @staticmethod
    def _approved_ceiling(scope: dict | None, limit: dict | None, metric: dict) -> Decimal:
        approved = [_decimal(row["max_spend_usd"]) for row in (scope, limit)
                    if row and row["max_spend_usd"] is not None]
        if not approved:
            return Decimal(0)
        if limit and limit["remaining_capacity"] is not None:
            approved.append(metric["spend"] / metric["outcomes"] * limit["remaining_capacity"]
                            if metric["outcomes"] else Decimal(0))
        return min(approved)

    def _supported_candidates(self, data: dict, pair_metrics: dict) -> dict:
        request = data["request"]
        threshold = re.search(r"Require at least (\d+) confirmed outcomes", request["question"], re.I)
        minimum = int(threshold.group(1)) if threshold else 1
        candidates = {}
        for scope in data["scopes"]:
            if not scope["eligible"]:
                continue
            scope_id = scope["scope_id"]
            for ad_id in {d["ad_id"] for d in data["deliveries"] if d["scope_id"] == scope_id}:
                pair = (scope_id, ad_id)
                metric = pair_metrics.get(pair) or self._metric(data, *pair)
                if (metric["primary"] is None or metric["meets"] is not True or
                        metric["outcomes"] < minimum or metric["spend"] <= 0):
                    continue
                ad = metric["cohort"][0]["ad"]
                if not ad or ad["ad_source"] != "campaign" or ad["campaign_id"] != request["campaign_id"]:
                    continue
                cap = self._approved_ceiling(scope, data["limits"].get(pair), metric)
                if cap <= 0:
                    continue
                score = (metric["primary"] / metric["spend"] if request["objective"] == "net_value"
                         else Decimal(metric["outcomes"]) / metric["spend"])
                if request["objective"] == "net_value" and score <= 0:
                    continue
                candidates[pair] = (score, cap)
        return candidates

    def _ranking_warning(self, data: dict, candidates: dict, pair_spend: dict) -> bool:
        """Flag an obvious dominated choice when specific terms need no review."""
        if not pair_spend:
            return False
        question = data["request"]["question"].lower()
        if any(term in question for term in ("approval", "approved", "production", "full-budget alternatives",
                                             "must run", "signed", "indivisible booking")) or any(
            any(term in limit["reason"].lower() for term in ("approval", "approved", "requires",
                                                            "must", "indivisible booking"))
            for limit in data["limits"].values()):
            return False
        if not candidates:
            return False
        funded_scores = [score for pair, (score, _) in candidates.items() if pair in pair_spend]
        return bool(funded_scores and max(score for score, _ in candidates.values()) >
                    max(funded_scores) + Decimal("0.000001"))

    @staticmethod
    def _metric(data: dict, scope_id: str, ad_id: str) -> dict:
        request = data["request"]
        cohort = [d for d in data["deliveries"] if d["scope_id"] == scope_id and d["ad_id"] == ad_id]
        by_outcome = {r["delivery_id"]: r for r in data["outcomes"]
                      if r["event"] == request["success_event"] and r["stage"] == "outcome"}
        by_secondary = {r["delivery_id"]: r for r in data["secondaries"]
                        if r["metric"] == request["secondary_metric"]}
        outcome = [by_outcome.get(d["delivery_id"]) for d in cohort]
        secondary = [by_secondary.get(d["delivery_id"]) for d in cohort]
        complete_outcome = bool(cohort) and all(r and r["count"] is not None and
            (not r["settles_on"] or r["settles_on"] <= request["as_of"]) for r in outcome)
        complete_secondary = bool(cohort) and all(r and r["numerator"] is not None and
            r["denominator"] is not None and (not r["settles_on"] or
            r["settles_on"] <= request["as_of"]) for r in secondary)
        count = sum(r["count"] for r in outcome if r and r["count"] is not None and
                    (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
        spend = sum(_decimal(d["spend_usd"]) for d, r in zip(cohort, outcome)
                    if r and r["count"] is not None and
                    (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
        numerator = sum(r["numerator"] for r in secondary if r and r["numerator"] is not None and
                        (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
        denominator = sum(r["denominator"] for r in secondary if r and r["denominator"] is not None and
                          (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
        rate = Decimal(100 * numerator) / denominator if complete_secondary and denominator else None
        limit = _decimal(request["secondary_limit_pct"])
        meets = None if rate is None else (rate <= limit if request["secondary_operator"] == "<=" else rate >= limit)
        objective = request["objective"]
        primary = None
        if complete_outcome and spend > 0:
            if objective == "cost_per_outcome":
                primary = spend / count if count else None
            elif objective == "max_confirmed_outcomes":
                primary = Decimal(count)
            elif objective == "net_value":
                signed = dict((ad, _decimal(value.replace(",", ""))) for value, ad in re.findall(
                    r"\$([\d,.]+)\s+(?:per qualifying unit\s+)?for\s+(ad_\d+)", request["question"], re.I))
                dated = re.search(r"published and effective on (\d{4}-\d{2}-\d{2})", request["question"], re.I)
                if dated and dated.group(1) > request["as_of"]:
                    signed = {}
                row = data["limits"].get((scope_id, ad_id))
                match = re.search(r"Contribution is \$([\d,.]+) per qualifying order", row["reason"], re.I) if row else None
                value = signed.get(ad_id)
                if value is None and match:
                    value = _decimal(match.group(1).replace(",", ""))
                if value is None and request["outcome_value_usd"]:
                    value = _decimal(request["outcome_value_usd"])
                if value is not None:
                    primary = Decimal(count) * (value - _decimal(request["incentive_cost_usd"] or 0)) - spend
        return {"primary": primary, "rate": rate, "meets": meets,
                "outcomes": count, "spend": spend, "numerator": numerator,
                "denominator": denominator, "complete_outcome": complete_outcome,
                "complete_secondary": complete_secondary, "cohort": cohort}

    def evaluate(self, plan: dict, case_id: str | None = None) -> dict:
        failures, warnings, steps = [], [], []
        case_id = case_id or (plan.get("case_id") if isinstance(plan, dict) else None)
        if case_id not in self.requests:
            return {"case_id": case_id, "verdict": "FAIL", "failures": ["unknown_case_id"],
                    "warnings": [], "trace_steps": ["format"]}
        data = self._case(case_id)
        request = data["request"]
        if not isinstance(plan, dict) or plan.get("case_id") != case_id:
            failures.append("case_id_mismatch")
        for name in JSON_FIELDS:
            if not isinstance(plan.get(name), list) or any(not isinstance(x, dict) for x in plan[name]):
                failures.append(f"schema:{name}")
        if not isinstance(plan.get("rationale"), str) or not plan["rationale"].strip():
            failures.append("schema:rationale")
        try:
            unallocated = _decimal(plan.get("unallocated_budget_usd"))
        except ValueError:
            failures.append("schema:unallocated_budget_usd")
            unallocated = Decimal(0)
        if any(code.startswith("schema:") for code in failures):
            return self._result(case_id, failures, warnings, ["format"])
        steps.append("format")

        refs = {r.get("source_id") for r in plan["evidence_refs_json"]}
        external = refs - data["refs"]
        if None in refs or any(not self._visible_peer_ref(ref, request["as_of"])
                               for ref in external if isinstance(ref, str)):
            failures.append("evidence:unknown_or_after_cutoff_reference")
        if external and not failures:
            warnings.append("evidence:peer_benchmark_needs_comparability_review")
        if case_id not in refs:
            warnings.append("evidence:request_not_cited")
        steps.append("evidence:raw_sources_and_cutoff")

        scope_map = {s["scope_id"]: s for s in data["scopes"]}
        pair_metrics = {}
        for metric in plan["decision_metrics_json"]:
            try:
                ad_id = metric["ad_variant_id"]
                scope_id = metric["scope"]["scope_id"]
                actual_primary, actual_secondary = metric["primary"], metric["secondary"]
                if not isinstance(actual_primary, dict) or not isinstance(actual_secondary, dict):
                    raise (KeyError("metric object"))
            except (KeyError, TypeError):
                failures.append("metrics:malformed_entry")
                continue
            expected = self._metric(data, scope_id, ad_id)
            if not expected["cohort"]:
                failures.append("metrics:unknown_pair")
                continue
            pair_metrics[(scope_id, ad_id)] = expected
            if actual_primary.get("name") != request["objective"] or actual_secondary.get("name") != request["secondary_metric"]:
                failures.append("metrics:wrong_metric")
            if not _near(actual_primary.get("value"), expected["primary"]):
                failures.append("metrics:primary_value")
            if not _near(actual_secondary.get("value"), expected["rate"]):
                failures.append("metrics:secondary_value")
            if actual_secondary.get("meets_limit") is not expected["meets"]:
                failures.append("metrics:secondary_limit_check")
            if (actual_secondary.get("operator") != request["secondary_operator"] or
                    not _near(actual_secondary.get("limit"), request["secondary_limit_pct"])):
                failures.append("metrics:secondary_rule")
        steps.append("reasoning:independent_metric_recalculation")

        scope_spend = defaultdict(Decimal)
        pair_spend = defaultdict(Decimal)
        total = Decimal(0)
        for line in plan["allocations_json"]:
            try:
                ad_id = line["ad_variant_id"]
                scope_id = line["scope"]["scope_id"]
                amount = _decimal(line["allocation_usd"])
            except (KeyError, TypeError, ValueError):
                failures.append("decision:malformed_allocation")
                continue
            total += amount
            scope_spend[scope_id] += amount
            pair_spend[(scope_id, ad_id)] += amount
            scope = scope_map.get(scope_id)
            expected = pair_metrics.get((scope_id, ad_id)) or self._metric(data, scope_id, ad_id)
            if (scope_id, ad_id) not in pair_metrics:
                failures.append("decision:funded_pair_missing_metric")
            ads = [d["ad"] for d in expected["cohort"]]
            if not scope or not scope["eligible"] or not ads or any(
                    not a or a["ad_source"] != "campaign" or a["campaign_id"] != request["campaign_id"] for a in ads):
                failures.append("decision:ineligible_pair")
            if amount <= 0:
                failures.append("decision:nonpositive_allocation")
            if expected["meets"] is not True or expected["primary"] is None:
                failures.append("decision:unconfirmed_or_secondary_breach")
            limit = data["limits"].get((scope_id, ad_id))
            cap = self._approved_ceiling(scope, limit, expected)
            if limit and "indivisible booking" in limit["reason"].lower() and amount != _decimal(limit["max_spend_usd"]):
                failures.append("decision:indivisible_booking")
            if pair_spend[(scope_id, ad_id)] > cap + Decimal("0.001"):
                failures.append("decision:pair_cap")
            cohort_ids = {d["delivery_id"] for d in expected["cohort"]}
            outcome_refs = {r["report_id"] for r in data["outcomes"] if r["delivery_id"] in cohort_ids
                            and r["event"] == request["success_event"] and r["stage"] == "outcome"}
            secondary_refs = {r["report_id"] for r in data["secondaries"] if r["delivery_id"] in cohort_ids
                              and r["metric"] == request["secondary_metric"]}
            if not (outcome_refs & refs) or not (secondary_refs & refs):
                failures.append("evidence:funded_pair_uncited")
            elif not outcome_refs.issubset(refs) or not secondary_refs.issubset(refs):
                warnings.append("evidence:partial_funded_trace")
        if any(amount > _decimal(scope_map[scope_id]["max_spend_usd"])
               for scope_id, amount in scope_spend.items()
               if scope_id in scope_map and scope_map[scope_id]["max_spend_usd"] is not None):
            failures.append("decision:scope_cap")
        if total < 0 or unallocated < 0 or total + unallocated != _decimal(request["budget_usd"]):
            failures.append("decision:budget_reconciliation")
        if not any(code.startswith("decision:") for code in failures):
            candidates = self._supported_candidates(data, pair_metrics)
            if self._ranking_warning(data, candidates, pair_spend):
                warnings.append("decision:better_supported_pair_unfunded")
            named_ads = set(re.findall(r"\bad_\d+\b", plan["rationale"]))
            if unallocated > 0 and any(
                ad_id not in named_ads and cap - pair_spend[(scope_id, ad_id)] >= Decimal("0.01")
                and (scope_map[scope_id]["max_spend_usd"] is None or
                     scope_spend[scope_id] < _decimal(scope_map[scope_id]["max_spend_usd"]))
                for (scope_id, ad_id), (_, cap) in candidates.items()
            ):
                warnings.append("decision:idle_budget_unexplained")
        steps.append("decision:raw_scope_caps_budget_secondary")

        memberships = defaultdict(lambda: defaultdict(list))
        for row in data["comparisons"]:
            memberships[row["comparison_id"]][row["arm_id"]].append(row["delivery_id"])
        reported = {c.get("comparison_id"): c for c in plan["comparisons_json"]
                    if c.get("status") == "analyzed"}
        for comparison_id, arms in memberships.items():
            comparison = reported.get(comparison_id)
            if comparison is None:
                failures.append("reasoning:missing_completed_comparison")
                continue
            if sorted(comparison.get("arms", [])) != sorted(arms):
                failures.append("reasoning:comparison_arms")
            if comparison_id not in refs:
                failures.append("evidence:comparison_uncited")
            reported_arms = {a.get("arm_id"): a for a in comparison.get("arm_results", [])
                             if isinstance(a, dict)}
            if not reported_arms:
                warnings.append("reasoning:comparison_arm_detail_omitted")
                continue
            for arm_id, delivery_ids in arms.items():
                arm = reported_arms.get(arm_id)
                if arm is None or sorted(arm.get("delivery_ids", [])) != sorted(delivery_ids):
                    failures.append("reasoning:comparison_membership")
                    continue
                selected = [d for d in data["deliveries"] if d["delivery_id"] in delivery_ids]
                outcomes = [r for r in data["outcomes"] if r["delivery_id"] in delivery_ids and
                            r["event"] == request["success_event"] and r["stage"] == "outcome"]
                secondary = [r for r in data["secondaries"] if r["delivery_id"] in delivery_ids and
                             r["metric"] == request["secondary_metric"]]
                complete = len(outcomes) == len(selected) and all(r["count"] is not None and
                    (not r["settles_on"] or r["settles_on"] <= request["as_of"]) for r in outcomes)
                complete_secondary = len(secondary) == len(selected) and all(
                    r["numerator"] is not None and r["denominator"] is not None and
                    (not r["settles_on"] or r["settles_on"] <= request["as_of"]) for r in secondary)
                count = sum(r["count"] for r in outcomes if r["count"] is not None and
                            (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
                spend = sum(_decimal(d["spend_usd"]) for d in selected if any(
                    r["delivery_id"] == d["delivery_id"] and r["count"] is not None and
                    (not r["settles_on"] or r["settles_on"] <= request["as_of"]) for r in outcomes))
                den = sum(r["denominator"] for r in secondary if r["denominator"] is not None and
                          (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
                num = sum(r["numerator"] for r in secondary if r["numerator"] is not None and
                          (not r["settles_on"] or r["settles_on"] <= request["as_of"]))
                rate = Decimal(100 * num) / den if complete_secondary and den else None
                if (not _near(arm.get("confirmed_outcomes"), count if complete else None) or
                        not _near(arm.get("historical_spend_usd"), spend) or
                        not _near(arm.get("secondary", {}).get("value"), rate)):
                    failures.append("reasoning:comparison_result")
                if request["objective"] == "cost_per_outcome":
                    primary = spend / count if complete and count else None
                    if not _near(arm.get("primary", {}).get("value"), primary):
                        failures.append("reasoning:comparison_primary")
            if comparison.get("isolated_element") and comparison.get("varied") != [comparison["isolated_element"]]:
                failures.append("reasoning:false_element_attribution")
            if comparison.get("isolated_element"):
                raw_changes = self._raw_design_changes(data, arms)
                if raw_changes != {comparison["isolated_element"]}:
                    failures.append("reasoning:false_element_attribution")
        steps.append("reasoning:raw_comparison_arms")

        proposals = [comparison for comparison in plan["comparisons_json"]
                     if comparison.get("status") == "proposed"]
        for (scope_id, _), limit in data["limits"].items():
            if not scope_map[scope_id]["eligible"] or "compute the result date" not in limit["reason"].lower():
                continue
            expected_slots = _expected_signed_slots(limit["reason"], request, unallocated)
            matching = [p for p in proposals if limit["limit_id"] in p.get("source_ids", [])]
            if len(matching) != 1 or limit["limit_id"] not in refs:
                failures.append("reasoning:missing_signed_test_feasibility")
                continue
            proposal = matching[0]
            if "single" in expected_slots:
                if not _matches_schedule(proposal, expected_slots["single"]):
                    failures.append("reasoning:signed_test_feasibility")
            else:
                for slot in expected_slots.values():
                    slot["feasible"] = slot["fits_budget"] and slot["fits_inventory"] and slot["fits_deadline"] is not False
                actual = proposal.get("slots")
                if not isinstance(actual, list) or len(actual) != len(expected_slots) or not all(
                    isinstance(slot, dict) and slot.get("name") in expected_slots
                    and _matches_schedule(slot, expected_slots[slot["name"]]) for slot in actual
                ) or {slot["name"] for slot in actual} != expected_slots.keys():
                    failures.append("reasoning:signed_test_feasibility")
                order = sorted(expected_slots, key=lambda name: (-expected_slots[name]["required_per_arm"],
                                                                 expected_slots[name]["estimated_cost_usd"]))
                selected = next((name for name in order if expected_slots[name]["feasible"]), None)
                reference = selected or order[0]
                totals = {key: expected_slots[reference][key] for key in (
                    "estimated_cost_usd", "result_date", "fits_budget", "fits_deadline", "fits_inventory"
                )}
                if proposal.get("selected_slot") != selected or not _matches_schedule(proposal, totals):
                    failures.append("reasoning:signed_test_feasibility")
        deadline = _readout_date(request) if any(p.get("result_date") for p in proposals) else None
        for comparison in proposals:
            if any(source_id not in data["refs"] for source_id in comparison.get("source_ids", [])):
                failures.append("evidence:test_source_unknown")
            varied = comparison.get("varied")
            if not isinstance(varied, list) or len(varied) != 1 or not comparison.get("held_fixed") or not comparison.get("decision_rule"):
                warnings.append("reasoning:weak_proposed_test_design")
            if "media_per_arm_usd" in comparison:
                expected_cost = 2 * _decimal(comparison["media_per_arm_usd"]) + _decimal(comparison.get("one_time_fee_usd", 0))
                if not _near(comparison.get("estimated_cost_usd"), expected_cost):
                    failures.append("reasoning:test_cost")
                pricing_text = request["question"] + " " + " ".join(
                    row["reason"] for row in data["limits"].values())
                quoted = re.search(r"\$([\d,.]+)\s+(?:of media\s+)?(?:per|for each)\s+arm|"
                                   r"media is \$([\d,.]+) per arm", pricing_text, re.I)
                if quoted:
                    quote = next(value for value in quoted.groups() if value is not None)
                    if not _near(comparison["media_per_arm_usd"], quote.replace(",", "")):
                        failures.append("reasoning:test_quote")
            if comparison.get("slots"):
                quote_text = " ".join(row["reason"] for row in data["limits"].values())
                for slot in comparison["slots"]:
                    if not isinstance(slot, dict) or slot.get("name") not in ("standard", "accelerated"):
                        failures.append("reasoning:test_slot")
                        continue
                    match = re.search(rf"{slot['name']} costs \$([\d,.]+) total", quote_text, re.I)
                    if match and not _near(slot.get("estimated_cost_usd"), match.group(1).replace(",", "")):
                        failures.append("reasoning:test_quote")
                    if slot.get("available_per_arm") is not None and slot.get("required_per_arm") is not None:
                        if slot.get("fits_inventory") is not (
                                slot["available_per_arm"] >= slot["required_per_arm"]):
                            failures.append("reasoning:test_inventory")
            if comparison.get("estimated_cost_usd") is not None:
                fits = _decimal(comparison["estimated_cost_usd"]) <= unallocated
                if comparison.get("fits_budget") is not fits or not _near(comparison.get("available_for_test_usd"), unallocated):
                    failures.append("reasoning:test_budget")
            if comparison.get("result_date") and deadline:
                if comparison.get("fits_deadline") is not (comparison["result_date"] <= deadline.isoformat()):
                    failures.append("reasoning:test_timing")
        steps.append("reasoning:test_feasibility")

        segment_map = {s["segment_report_id"]: s for s in data["segments"]}
        ad_map = {d["ad_id"]: d["ad"] for d in data["deliveries"] if d["ad"]}
        def check_visual(rec: dict) -> None:
            claim = visual_claim(rec, data, self.dataset)
            result = self.visual_results.get(claim["claim_id"]) if claim else None
            if result and (result.get("asset_sha256") != claim["asset_sha256"] or
                           result.get("source_id") != claim["source_id"] or
                           not result.get("response_id") or
                           not isinstance(result.get("supporting_detail"), str) or
                           not result["supporting_detail"].strip()):
                result = None
            if result and claim["served_window_ms"]:
                seconds = result.get("frame_seconds")
                window = claim["served_window_ms"]
                if (not isinstance(seconds, (int, float)) or
                        not window[0] / 1000 <= seconds <= window[1] / 1000):
                    result = None
            verdict = result.get("verdict") if result else "uncertain"
            if verdict == "contradicted":
                failures.append("creative:visual_claim_contradicted")
            elif verdict != "verified":
                warnings.append("creative:visual_detail_uncertain")
        for rec in plan["creative_recommendations_json"]:
            ad = ad_map.get(rec.get("ad_variant_id"))
            source = rec.get("source_id")
            if not ad or (source is not None and source not in data["refs"]):
                failures.append("creative:unknown_source")
            elif source is None and rec.get("reference"):
                warnings.append("creative:uncited_reference_needs_review")
            elif source == ad["ad_id"] and rec.get("reference") not in (ad["ad_copy"], ad["cta"]):
                # Visual detail needs independent image/frame inspection. A
                # shared annotation is not independent verification.
                if not ad["media_path"] or not (self.dataset / ad["media_path"]).is_file():
                    failures.append("creative:missing_media")
                else:
                    check_visual(rec)
            elif source in segment_map:
                segment = segment_map[source]
                if not any(d["delivery_id"] == segment["delivery_id"] and d["ad_id"] == ad["ad_id"]
                           for d in data["deliveries"]):
                    failures.append("creative:segment_wrong_ad")
                if not ad["media_path"] or not (self.dataset / ad["media_path"]).is_file():
                    failures.append("creative:missing_media")
                else:
                    start, end = segment["segment_start_ms"] / 1000, segment["segment_end_ms"] / 1000
                    bounds = _video_bounds(rec.get("reference"))
                    duration = _mp4_duration(self.dataset / ad["media_path"])
                    if (bounds is None or abs(bounds[0] - start) > 0.02 or
                            abs(bounds[1] - end) > 0.02 or duration is None or end > duration + 0.05):
                        failures.append("creative:video_window")
                if rec.get("observed_detail"):
                    check_visual(rec)
        steps.append("creative:source_and_media_check")
        return self._result(case_id, failures, warnings, steps)

    @staticmethod
    def _result(case_id: str, failures: list[str], warnings: list[str], steps: list[str]) -> dict:
        failures = sorted(set(failures))
        warnings = sorted(set(warnings))
        return {"case_id": case_id, "verdict": "FAIL" if failures else "WARN" if warnings else "PASS",
                "failures": failures, "warnings": warnings, "trace_steps": steps}


def validate_output_csv(path: Path, expected_case_ids: set[str]) -> list[str]:
    """G10/G11 for a generated root output.csv, independent of the agent."""
    errors = []
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != OUTPUT_FIELDS:
            errors.append("header")
        seen = []
        for row in reader:
            seen.append(row.get("case_id"))
            for field in JSON_FIELDS:
                try:
                    value = json.loads(row[field])
                    if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
                        errors.append(f"{row.get('case_id')}:{field}:shape")
                except (KeyError, TypeError, json.JSONDecodeError):
                    errors.append(f"{row.get('case_id')}:{field}:json")
        if len(seen) != len(expected_case_ids) or set(seen) != expected_case_ids or len(seen) != len(set(seen)):
            errors.append("case_coverage")
    return errors
