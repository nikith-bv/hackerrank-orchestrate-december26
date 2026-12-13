"""Evidence-grounded per-case plan assembly and G6–G9 checks."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from comparison import analyze_completed
from approval import apply_approval
from creative import _observations, creative_citations_valid, recommend_creative
from decision import allocate, build_candidates
from evidence import DATASET
from test_design import _date_in, propose_test


def _sources(pack: dict) -> dict[str, str]:
    request = pack["request"]
    sources = {
        request["case_id"]: (f"Request: ${request['budget_usd']:.2f}, {request['objective']}, "
                              f"{request['secondary_metric']} {request['secondary_operator']} "
                              f"{request['secondary_limit_pct']}%, cutoff {request['as_of']}."),
        pack["brief"]["source_id"]: "Campaign brief and qualifying-outcome definition.",
    }
    for scope in pack["scopes"]:
        sources[scope["scope_id"]] = (f"{scope['region']} eligibility={bool(scope['eligible'])}; "
                                      f"spend cap ${scope['max_spend_usd'] or 0:.2f}.")
        for limit in scope["ad_limits"]:
            sources[limit["limit_id"]] = (f"Ad {limit['ad_id']} cap ${limit['max_spend_usd']:.2f}; "
                                           f"remaining capacity {limit['remaining_capacity']}; "
                                           f"signed terms: {limit['reason']}")
        for delivery in scope["deliveries"]:
            ad = delivery["ad"]
            if ad:
                note = _observations().get(ad["media_path"])
                sources[ad["ad_id"]] = (f"Creative copy: {ad['ad_copy']} CTA: {ad['cta']}; "
                                          f"media: {ad['media_path']}. "
                                          + (f"Inspected media: {note.get('detail') or '; '.join(f['detail'] for f in note.get('frames', []))}" if note else ""))
            sources[delivery["delivery_id"]] = (f"{delivery['ad_id']} in {scope['scope_id']} on "
                                                    f"{delivery['delivery_date']}; spend "
                                                    f"${delivery['spend_usd']:.2f}, impressions "
                                                    f"{delivery['impressions']}, clicks {delivery['clicks']}.")
            for report in delivery["outcome_reports"]:
                sources[report["report_id"]] = (f"{report['event']} count {report['count']} "
                                                 f"({report['status']}); delivery {delivery['delivery_id']}, "
                                                 f"published {report['reported_on']}.")
            for report in delivery["secondary_reports"]:
                sources[report["report_id"]] = (f"{report['metric']} {report['numerator']}/"
                                                 f"{report['denominator']} ({report['status']}); "
                                                 f"delivery {delivery['delivery_id']}, "
                                                 f"published {report['reported_on']}.")
            for segment in delivery["video_segments"]:
                note = _observations().get(ad["media_path"], {}) if ad else {}
                frame_details = [frame["detail"] for frame in note.get("frames", [])
                                 if segment["segment_start_ms"] <= frame["at_seconds"] * 1000
                                 <= segment["segment_end_ms"]]
                sources[segment["segment_report_id"]] = (
                    f"Video window {segment['segment_start_ms']}–{segment['segment_end_ms']} ms, "
                    f"{segment['playbacks_at_start']} starts and {segment['cta_clicks']} CTA clicks; "
                    f"delivery {delivery['delivery_id']}. " + "; ".join(frame_details))
    for row in pack["comparisons"]:
        sources[row["comparison_id"]] = (f"Completed comparison, assigned {row['delivery_id']} "
                                         f"to {row['arm_id']}; design: {row['changed_element']}")
    return sources


def _metrics(decision: dict) -> list[dict]:
    return [{"ad_variant_id": c["ad_variant_id"],
             "scope": {"scope_id": c["scope_id"]},
             "primary": c["primary"], "secondary": c["secondary"]}
            for c in decision["candidates"]]


def _rationale(pack: dict, decision: dict, comparisons: list[dict]) -> str:
    request = pack["request"]
    by_pair = {(c["ad_variant_id"], c["scope_id"]): c for c in decision["candidates"]}
    scopes = {s["scope_id"]: s for s in pack["scopes"]}
    if decision["allocations"]:
        phrases = []
        for line in decision["allocations"]:
            ad_id, scope_id = line["ad_variant_id"], line["scope"]["scope_id"]
            c = by_pair[(ad_id, scope_id)]
            primary = c["primary"]
            secondary = c["secondary"]
            phrases.append(f"${line['allocation_usd']:.2f} to {ad_id} in {scopes[scope_id]['region']} "
                           f"({primary['name']} {primary['value']:.2f} {primary['unit']}; "
                           f"{secondary['name']} {secondary['value']:.2f}% "
                           f"{secondary['operator']} {secondary['limit']:.2f}%)")
        text = "Fund " + "; ".join(phrases) + "."
    else:
        text = ("No approved ad and placement has confirmed qualifying evidence that passes "
                "the secondary limit within a bookable scope.")
    if decision["unallocated_budget_usd"] > 0:
        text += (f" Leave ${decision['unallocated_budget_usd']:.2f} of the "
                 f"${request['budget_usd']:.2f} rollout budget unallocated; "
                 "the remaining options are capped, closed, awaiting review, unapproved, or outside the client limit.")
    completed = next((comparison for comparison in comparisons
                      if comparison["status"] == "analyzed"), None)
    if completed:
        text += (f" Completed comparison {completed['comparison_id']} uses both arms; "
                 "the result is detailed in comparisons_json.")
    return text


def _needs_visual_review(pack: dict, proposed: dict | None) -> bool:
    q = pack["request"]["question"].lower()
    required = any(term in q for term in ("actual footage", "actual product image", "inspect their covers",
                                      "address visible in the asset", "use the clip itself",
                                      "what the two delivered cuts actually show", "portion viewers saw",
                                      "match the delivered opening", "inspect the image")) or (
        proposed is not None and proposed["varied"][0] in ("image crop", "cup count", "video opening")
    )
    if not required:
        return False
    media = {d["ad"]["media_path"] for s in pack["scopes"] for d in s["deliveries"]
             if d["ad"] and d["ad"]["media_path"]}
    return not bool(media) or not all(path in _observations() for path in media)


def check_reasoning(pack: dict, plan: dict, dataset: Path = DATASET) -> dict[str, bool]:
    sources = _sources(pack)
    refs = {r["source_id"] for r in plan["evidence_refs_json"]}
    used = {pack["request"]["case_id"], pack["brief"]["source_id"]}
    for c in plan["decision_core"]["candidates"]:
        if c["fundable"] or c["primary"]["status"] == "pending" or c["secondary"]["status"] == "pending":
            used.update(c["source_ids"])
            used.add(c["scope_id"])
            used.add(c["ad_variant_id"])
    for comparison in plan["comparisons_json"]:
        if comparison["status"] == "analyzed":
            used.add(comparison["comparison_id"])
            for arm in comparison["arm_results"]:
                used.update(arm["source_ids"])
                used.update(arm["delivery_ids"])
        else:
            used.update(comparison["source_ids"])
    for rec in plan["creative_recommendations_json"]:
        used.add(rec["source_id"])
    g6 = refs.issubset(sources) and used.issubset(refs)
    g7 = all(c["isolated_element"] is None or c["varied"] == [c["isolated_element"]]
             for c in plan["comparisons_json"] if c["status"] == "analyzed")
    g8 = True
    for c in plan["comparisons_json"]:
        if c["status"] != "proposed":
            continue
        if "media_per_arm_usd" in c:
            expected = round(2 * c["media_per_arm_usd"] + c["one_time_fee_usd"], 2)
            # Signed slot quotes replace the basic per-arm quote.
            if "slots" not in c and (c["estimated_cost_usd"] != expected
                                     or c["fits_budget"] != (expected <= c["available_for_test_usd"])):
                g8 = False
        if "result_date" in c and c["result_date"]:
            q = pack["request"]["question"]
            due = (_date_in(q, date.fromisoformat(pack["request"]["as_of"]).year)
                   if "result by that review" in q.lower() else None)
            due = due or (date.fromisoformat(pack["request"]["decision_deadline"])
                          if pack["request"]["decision_deadline"] else None)
            if due and c["fits_deadline"] != (date.fromisoformat(c["result_date"]) <= due):
                g8 = False
    g9 = creative_citations_valid(pack, plan["creative_recommendations_json"], dataset)
    return {"G6_evidence_traceability": g6, "G7_attribution_honesty": g7,
            "G8_test_feasibility": g8, "G9_creative_citations": g9}


def complete_plan(pack: dict, dataset: Path = DATASET) -> dict:
    core = allocate(pack, apply_approval(pack, build_candidates(pack)))
    comparisons = analyze_completed(pack, core["candidates"])
    proposed = propose_test(pack, core)
    if proposed:
        comparisons.append(proposed)
    creative = recommend_creative(pack, core, proposed, dataset)
    sources = _sources(pack)
    used = {pack["request"]["case_id"], pack["brief"]["source_id"]}
    for c in core["candidates"]:
        if c["fundable"] or c["primary"]["status"] == "pending" or c["secondary"]["status"] == "pending":
            used.update(c["source_ids"])
            used.add(c["scope_id"])
            used.add(c["ad_variant_id"])
    for comparison in comparisons:
        if comparison["status"] == "analyzed":
            used.add(comparison["comparison_id"])
            for arm in comparison["arm_results"]:
                used.update(arm["source_ids"])
                used.update(arm["delivery_ids"])
        else:
            used.update(comparison["source_ids"])
    for rec in creative:
        used.add(rec["source_id"])
    plan = {"case_id": core["case_id"], "allocations_json": core["allocations"],
            "unallocated_budget_usd": core["unallocated_budget_usd"],
            "decision_metrics_json": _metrics(core),
            "creative_recommendations_json": creative,
            "comparisons_json": comparisons,
            "evidence_refs_json": [{"source_id": source, "detail": sources[source]}
                                   for source in sorted(used) if source in sources],
            "rationale": _rationale(pack, core, comparisons),
            "needs_visual_review": _needs_visual_review(pack, proposed),
            "decision_core": core}
    plan["guardrails"] = {**core["guardrails"], **check_reasoning(pack, plan, dataset)}
    if not all(plan["guardrails"].values()):
        raise ValueError(f"{core['case_id']}: reasoning guardrail failure {plan['guardrails']}")
    return plan
