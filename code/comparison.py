"""Completed A/B comparisons from the same cutoff-safe delivery cohorts."""

from __future__ import annotations

from collections import defaultdict

from decision import build_candidates


def analyze_completed(pack: dict, candidates: list[dict] | None = None) -> list[dict]:
    request = pack["request"]
    candidates = build_candidates(pack) if candidates is None else candidates
    by_pair = {(c["scope_id"], c["ad_variant_id"]): c for c in candidates}
    delivery = {d["delivery_id"]: (d, s) for s in pack["scopes"] for d in s["deliveries"]}
    comparisons = defaultdict(list)
    for row in pack["comparisons"]:
        if row["delivery_id"] in delivery:
            comparisons[row["comparison_id"]].append(row)
    results = []
    for comparison_id, rows in sorted(comparisons.items()):
        arms = defaultdict(list)
        for row in rows:
            arms[row["arm_id"]].append(row)
        arm_results = []
        for arm_id, memberships in sorted(arms.items()):
            selected = [delivery[row["delivery_id"]] for row in memberships]
            outcome_rows = [r for d, _ in selected for r in d["outcome_reports"]
                            if r["event"] == request["success_event"] and r["stage"] == "outcome"]
            secondary_rows = [r for d, _ in selected for r in d["secondary_reports"]
                              if r["metric"] == request["secondary_metric"]]
            complete_outcomes = len(outcome_rows) == len(selected) and all(r["status"] == "confirmed" for r in outcome_rows)
            complete_secondary = len(secondary_rows) == len(selected) and all(r["status"] == "confirmed" for r in secondary_rows)
            settled_delivery_ids = {r["delivery_id"] for r in outcome_rows if r["status"] == "confirmed"}
            spend = sum(d["spend_usd"] for d, _ in selected if d["delivery_id"] in settled_delivery_ids)
            outcomes = sum(r["count"] for r in outcome_rows if r["status"] == "confirmed")
            numerator = sum(r["numerator"] for r in secondary_rows if r["status"] == "confirmed")
            denominator = sum(r["denominator"] for r in secondary_rows if r["status"] == "confirmed")
            rate = 100 * numerator / denominator if complete_secondary and denominator else None
            meets = None if rate is None else (rate <= request["secondary_limit_pct"]
                                                if request["secondary_operator"] == "<="
                                                else rate >= request["secondary_limit_pct"])
            objective = request["objective"]
            if objective == "cost_per_outcome":
                primary = spend / outcomes if complete_outcomes and outcomes else None
            elif objective == "max_confirmed_outcomes":
                primary = outcomes if complete_outcomes else None
            else:
                values = {d["delivery_id"]: by_pair.get((s["scope_id"], d["ad_id"]), {}).get("unit_contribution_usd")
                          for d, s in selected}
                primary = (sum(r["count"] * values[r["delivery_id"]] for r in outcome_rows) - spend
                           if complete_outcomes and all(value is not None for value in values.values()) else None)
            arm_results.append({
                "arm_id": arm_id, "delivery_ids": [d["delivery_id"] for d, _ in selected],
                "ad_variant_ids": sorted({d["ad_id"] for d, _ in selected}),
                "scope_ids": sorted({s["scope_id"] for _, s in selected}),
                "historical_spend_usd": round(spend, 2),
                "confirmed_outcomes": outcomes if complete_outcomes else None,
                "primary": {"name": objective, "value": round(primary, 2) if primary is not None else None,
                            "status": "confirmed" if primary is not None else "pending" if any(r["status"] == "pending" for r in outcome_rows) else "unavailable"},
                "secondary": {"name": request["secondary_metric"],
                              "numerator": numerator if complete_secondary else None,
                              "denominator": denominator if complete_secondary else None,
                              "value": round(rate, 2) if rate is not None else None,
                              "status": "confirmed" if rate is not None else "pending" if any(r["status"] == "pending" for r in secondary_rows) else "unavailable",
                              "meets_limit": meets},
                "source_ids": [r["report_id"] for r in outcome_rows + secondary_rows],
            })
        # The design can isolate only an observed single change. Comparing two
        # different files cannot establish which scene or visual detail caused it.
        ads = [delivery[r["delivery_id"]][0]["ad"] for r in rows]
        scopes = [delivery[r["delivery_id"]][1] for r in rows]
        varied = []
        held_fixed = []
        for label, values in (
            ("ad copy", [a["ad_copy"] if a else None for a in ads]),
            ("CTA", [a["cta"] if a else None for a in ads]),
            ("media asset", [a["media_path"] if a else None for a in ads]),
            ("audience", [s["audience"] for s in scopes]),
            ("placement", [(s["platform"], s["channel"]) for s in scopes]),
            ("language setting", [s["language"] for s in scopes]),
            ("delivery date", [delivery[r["delivery_id"]][0]["delivery_date"] for r in rows]),
        ):
            (held_fixed if len(set(values)) == 1 else varied).append(label)
        windows = [tuple((segment["segment_start_ms"], segment["segment_end_ms"])
                         for segment in delivery[r["delivery_id"]][0]["video_segments"])
                   for r in rows]
        if any(windows) and len(set(windows)) > 1:
            varied.append("video playback window")
        elif any(windows):
            held_fixed.append("video playback window")
        if len({round(a["historical_spend_usd"], 2) for a in arm_results}) == 1:
            held_fixed.append("arm spend")
        else:
            varied.append("arm spend")
        isolated = len(varied) == 1 and varied[0] in ("ad copy", "CTA", "media asset")
        if "media asset" in varied and all(a and a["media_path"] for a in ads):
            isolated = False  # full media swap does not isolate an internal element
        summaries = []
        for arm in arm_results:
            p = arm["primary"]
            s = arm["secondary"]
            primary_text = (f"{p['value']} {objective}" if p["value"] is not None else f"{p['status']} {objective}")
            secondary_text = (f"{s['value']}% {request['secondary_metric']} ({s['numerator']}/{s['denominator']}, "
                              f"{'passes' if s['meets_limit'] else 'fails'} {request['secondary_limit_pct']}%)"
                              if s["value"] is not None else f"{s['status']} {request['secondary_metric']}")
            summaries.append(f"{arm['arm_id']}: {arm['confirmed_outcomes']} qualifying outcomes from "
                             f"${arm['historical_spend_usd']:.2f} when settled; {primary_text}; {secondary_text}")
        finding = "; ".join(summaries) + "."
        if not isolated:
            finding += " The result compares the delivered arms, not an isolated internal creative detail."
        results.append({
            "status": "analyzed", "comparison_id": comparison_id,
            "arms": sorted(arms), "varied": varied or ["recorded treatment"],
            "held_fixed": held_fixed, "isolated_element": varied[0] if isolated else None,
            "design_note": rows[0]["changed_element"], "finding": finding,
            "arm_results": arm_results,
        })
    return results
