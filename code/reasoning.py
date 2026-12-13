"""Evidence-grounded per-case plan assembly and G6–G9 checks."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from pathlib import Path

from comparison import analyze_completed
from approval import apply_approval
from creative import _observations, creative_citations_valid, recommend_creative
from decision import _is_full_reservation, _minimum_outcomes, allocate, build_candidates
from evidence import DATASET
from test_design import propose_test, result_deadline, signed_test


def _sources(pack: dict) -> dict[str, str]:
    request = pack["request"]
    sources = {
        request["case_id"]: (f"Request: ${request['budget_usd']:.2f}, {request['objective']}, "
                              f"{request['secondary_metric']} {request['secondary_operator']} "
                              f"{request['secondary_limit_pct']}%, cutoff {request['as_of']}."),
        pack["brief"]["source_id"]: "Campaign brief and qualifying-outcome definition.",
    }
    observations = _observations()
    for scope in pack["scopes"]:
        scope_cap = scope["max_spend_usd"]
        ceiling = f"spend cap ${scope_cap:.2f}" if scope_cap is not None else "no scope-level ceiling"
        sources[scope["scope_id"]] = (f"{scope['region']} eligibility={bool(scope['eligible'])}; "
                                      f"{ceiling}.")
        for limit in scope["ad_limits"]:
            ad_cap = limit["max_spend_usd"]
            ceiling = f"cap ${ad_cap:.2f}" if ad_cap is not None else "has no stated spend ceiling"
            sources[limit["limit_id"]] = (f"Ad {limit['ad_id']} {ceiling}; "
                                           f"remaining capacity {limit['remaining_capacity']}; "
                                           f"signed terms: {limit['reason']}")
        for delivery in scope["deliveries"]:
            ad = delivery["ad"]
            if ad:
                note = observations.get(ad["media_path"])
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
                note = observations.get(ad["media_path"], {}) if ad else {}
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
             "primary": c["primary"], "secondary": c["secondary"],
             **({"booking_projection": {"price_usd": c["booking_price_usd"],
                                        "projected_outcomes": c["projected_outcomes_at_cap"],
                                        "net_value_usd": c["projected_net_value_at_cap_usd"]}}
                if "booking_price_usd" in c else {})}
            for c in decision["candidates"]]


def _eligible_clients(candidates: list[dict]) -> list[dict]:
    return [c for c in candidates if c["scope_eligible"] and "not_client_campaign_ad" not in c["reasons"]]


def _rationale(pack: dict, decision: dict, comparisons: list[dict]) -> str:
    request = pack["request"]
    candidates = _eligible_clients(decision["candidates"])
    by_pair = {(c["ad_variant_id"], c["scope_id"]): c for c in candidates}
    scopes = {s["scope_id"]: s for s in pack["scopes"]}
    spent = defaultdict(float)
    placements = []
    for line in decision["allocations"]:
        ad_id, scope_id = line["ad_variant_id"], line["scope"]["scope_id"]
        c = by_pair[(ad_id, scope_id)]
        spent[scope_id] += line["allocation_usd"]
        primary, secondary = c["primary"], c["secondary"]
        historical = {"cost_per_outcome": f"${primary['value']:.2f} historical cost per outcome",
                      "max_confirmed_outcomes": f"{primary['value']:g} historical outcomes",
                      "net_value": f"${primary['value']:.2f} historical net value"}[primary["name"]]
        projection = ""
        if "booking_price_usd" in c:
            net = c["projected_net_value_at_cap_usd"]
            projection = (f"${net:g} projected net, " if primary["name"] == "net_value" and net is not None
                          else f"{c['projected_outcomes_at_cap']} projected outcomes, ")
        placements.append(f"${line['allocation_usd']:g} to {ad_id}/{scope_id} "
                          f"({projection}{historical}, "
                          f"{secondary['value']:.2f}% {secondary['operator']} {secondary['limit']:g}%)")
    parts = ["Fund " + ", ".join(placements) + "."] if placements else []
    balance = decision["unallocated_budget_usd"]
    if balance:
        parts.append(f"Leave ${balance:g} of ${request['budget_usd']:g} unallocated.")
    elif not placements:
        parts.append("The request has no rollout budget available.")
    funded = {(line["ad_variant_id"], line["scope"]["scope_id"]) for line in decision["allocations"]}
    scope_count = len({scope for _, scope in by_pair})
    minimum = _minimum_outcomes(request["question"])
    single = (_is_full_reservation(request["question"])
              or any(c["indivisible_booking_usd"] is not None for c in candidates))
    blockers = defaultdict(list)
    unlocks = []
    for c in candidates:
        ad_id, scope_id = c["ad_variant_id"], c["scope_id"]
        reasons = c["reasons"]
        label = f"{ad_id}/{scope_id}" if scope_count > 1 else ad_id
        if (ad_id, scope_id) in funded:
            continue
        creative_rejected = "creative_approval_not_met" in reasons
        if not balance and not creative_rejected:
            continue
        primary, secondary = c["primary"], c["secondary"]
        if creative_rejected:
            reason = "fails the signed creative requirement"
            unlocks.append(f"reassess {label} after creative clearance")
        elif "no_approved_spend_ceiling" in reasons:
            reason = "has no approved spend ceiling"
            unlocks.append(f"reassess {label} with a signed ceiling")
        elif primary["status"] in ("pending", "partial_window") or secondary["status"] in ("pending", "partial_window"):
            dates = [r["settles_on"] for d in scopes[scope_id]["deliveries"] if d["ad_id"] == ad_id
                     for r in d["outcome_reports"] + d["secondary_reports"]
                     if r["status"] == "pending" and r["settles_on"]
                     and (r.get("metric") == request["secondary_metric"] or
                          (r.get("event") == request["success_event"] and r.get("stage") == "outcome"))]
            reason = f"awaits reports through {max(dates)}" if dates else "awaits complete reports"
            unlocks.append(f"reassess {label} once the reports settle")
        elif secondary["meets_limit"] is False:
            reason = (f"records {secondary['value']:.2f}% versus a "
                      f"{secondary['operator']} {secondary['limit']:g}% limit")
            unlocks.append(f"reassess {label} if its settled rate meets the limit")
        elif primary["status"] != "confirmed" or secondary["meets_limit"] is None or not c["confirmed_outcomes"]:
            reason = "lacks confirmed qualifying evidence" if not c["confirmed_outcomes"] or primary["status"] != "confirmed" else "lacks a confirmed secondary result"
            unlocks.append(f"reassess {label} when qualifying evidence is confirmed")
        elif c["confirmed_outcomes"] < minimum:
            reason = f"has {c['confirmed_outcomes']} confirmed outcomes against a minimum of {minimum}"
            unlocks.append(f"reassess {label} at {minimum} confirmed outcomes")
        elif "no_spend_headroom" in reasons:
            reason = "has no spend or capacity headroom"
            unlocks.append(f"reassess {label} with additional approved headroom")
        elif ("nonpositive_or_unknown_net_value" in reasons or
              (c.get("projected_net_value_at_cap_usd") is not None and c["projected_net_value_at_cap_usd"] <= 0)):
            reason = "has no supported positive net value at the quoted terms"
            unlocks.append(f"reassess {label} if signed terms support positive net value")
        elif single:
            price = c["indivisible_booking_usd"] if c["indivisible_booking_usd"] is not None else c["cap_usd"]
            if price > request["budget_usd"] or price > c["cap_usd"]:
                reason = f"requires a ${price:g} booking beyond its available budget or capacity"
                unlocks.append(f"reassess {label} with an affordable approved block")
            elif c.get("projected_outcomes_at_cap") is not None and funded:
                value = c.get("projected_net_value_at_cap_usd")
                projection = f"${value:g} net" if request["objective"] == "net_value" and value is not None else f"{c['projected_outcomes_at_cap']} outcomes"
                reason = f"projects {projection} and loses the single booking"
                unlocks.append(f"reassess {label} if settled results improve its signed-price projection")
            else:
                reason = "has no eligible winning whole booking"
        else:
            scope_cap = scopes[scope_id]["max_spend_usd"]
            reason = (f"shares the exhausted ${scope_cap:g} scope cap" if scope_cap is not None
                      and spent[scope_id] >= scope_cap - 0.001 else "cannot use the remaining rollout budget")
            unlocks.append(f"reassess {label} with approved spend headroom")
        blockers[reason].append(label)
    for reason, labels in blockers.items():
        if len(labels) > 1 and reason.startswith(("has ", "lacks ", "fails ", "awaits ", "records ", "requires ", "projects ", "shares ")):
            verb, rest = reason.split(" ", 1)
            reason = {"has": "have", "lacks": "lack", "fails": "fail", "awaits": "await",
                      "records": "record", "requires": "require", "projects": "project", "shares": "share"}[verb] + " " + rest
        parts.append(f"{', '.join(labels)} {reason}.")
    if balance and not blockers:
        if funded:
            parts.append("Funded placements reached their approved spend or capacity ceilings.")
            unlocks.append("reassess with more approved spend capacity")
        else:
            parts.append("Eligible placements have no client delivery records by the cutoff.")
            unlocks.append("reassess once eligible client delivery is reported")
    completed = next((c for c in comparisons if c["status"] == "analyzed"), None)
    if completed:
        readout = []
        for arm in completed["arm_results"]:
            p, s = arm["primary"], arm["secondary"]
            primary = f"{p['value']:g}" if p["value"] is not None else p["status"]
            limit = "limit unknown" if s["meets_limit"] is None else "passes limit" if s["meets_limit"] else "fails limit"
            readout.append(f"{arm['arm_id']} {primary} ({limit})")
        metric = completed["arm_results"][0]["primary"]["name"].replace("_", " ")
        parts.append(f"Completed comparison {completed['comparison_id']} ({metric}) gives {', '.join(readout)}.")
    test = next((c for c in comparisons if c["status"] == "proposed" and c.get("result_date")), None)
    if test and test.get("slots") and not test["selected_slot"]:
        slots = {slot["name"]: slot for slot in test["slots"]}
        standard, accelerated = slots["standard"], slots["accelerated"]
        parts.append(f"The standard test reports {standard['result_date']}. The accelerated slot has "
                     f"{accelerated['available_per_arm']} of {accelerated['required_per_arm']} needed per arm.")
        unlocks.insert(0, f"reassess the accelerated test with {accelerated['required_per_arm']} approved people per arm")
    elif test:
        slot = f" {test['selected_slot']}" if test.get("selected_slot") else ""
        cost = test["estimated_cost_usd"]
        parts.append(f"The{slot} test costs ${cost:g} and reports {test['result_date']}.")
        if not test["fits_budget"]:
            unlocks.insert(0, f"the test needs ${cost - balance:g} more in the test budget")
        elif not test["fits_deadline"]:
            unlocks.insert(0, "the test needs an earlier start or a later readout deadline")
    if unlocks:
        parts.append(unlocks[0][0].upper() + unlocks[0][1:] + ".")
    return " ".join(parts)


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
    for c in _eligible_clients(plan["decision_core"]["candidates"]):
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
    request = pack["request"]
    balance = plan["unallocated_budget_usd"]
    proposals = [c for c in plan["comparisons_json"] if c["status"] == "proposed"]
    g8 = True
    for scope in pack["scopes"]:
        for limit in scope["ad_limits"] if scope["eligible"] else []:
            expected = signed_test(limit["reason"], request, balance)
            if expected and not any(limit["limit_id"] in c["source_ids"] and
                                    all(c.get(key) == value for key, value in expected.items())
                                    for c in proposals):
                g8 = False
    for c in plan["comparisons_json"]:
        if c["status"] != "proposed":
            continue
        if "available_for_test_usd" in c and c["available_for_test_usd"] != balance:
            g8 = False
        if "media_per_arm_usd" in c:
            expected = round(2 * c["media_per_arm_usd"] + c["one_time_fee_usd"], 2)
            # Signed slot quotes replace the basic per-arm quote.
            if "slots" not in c and (c["estimated_cost_usd"] != expected
                                     or c["fits_budget"] != (expected <= c["available_for_test_usd"])):
                g8 = False
        if "result_date" in c and c["result_date"]:
            due = result_deadline(request)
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
    for c in _eligible_clients(core["candidates"]):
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
