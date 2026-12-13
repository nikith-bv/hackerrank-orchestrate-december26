"""Deterministic metrics, allocation, and G1–G5 checks.

This is a decision core, not the final prose/creative agent. Every candidate
retains the report and limit IDs that support its measured values and cap.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from decimal import Decimal, ROUND_DOWN

CENT = Decimal("0.01")


def money(value: int | float | str | Decimal) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_DOWN)


def _as_number(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _wilson_95(numerator: int, denominator: int) -> list[float] | None:
    """Descriptive 95% interval for a secondary proportion, in percent."""
    if denominator <= 0:
        return None
    z = 1.959963984540054
    p = numerator / denominator
    z2 = z * z
    center = (p + z2 / (2 * denominator)) / (1 + z2 / denominator)
    half = (z * math.sqrt(p * (1 - p) / denominator + z2 / (4 * denominator**2))
            / (1 + z2 / denominator))
    return [round(100 * max(0, center - half), 2),
            round(100 * min(1, center + half), 2)]


def _signed_values(request: dict) -> dict[str, Decimal]:
    """Read explicit per-ad terms in the request; dated terms must be in force."""
    question = request["question"]
    dated = re.search(r"published and effective on (\d{4}-\d{2}-\d{2})", question, re.I)
    if dated and dated.group(1) > request["as_of"]:
        return {}
    return {ad: Decimal(value.replace(",", "")) for value, ad in re.findall(
        r"\$([\d,.]+)\s+(?:per qualifying unit\s+)?for\s+(ad_\d+)", question, re.I
    )}


def _contribution(request: dict, limit: dict | None, ad_id: str,
                  signed: dict[str, Decimal]) -> tuple[Decimal | None, str | None]:
    if ad_id in signed:
        return signed[ad_id], request["case_id"]
    if limit:
        match = re.search(r"Contribution is \$([\d,.]+) per qualifying order", limit["reason"], re.I)
        if match:
            return Decimal(match.group(1).replace(",", "")), limit["limit_id"]
    if request["outcome_value_usd"] is not None:
        return Decimal(str(request["outcome_value_usd"])), request["case_id"]
    return None, None


def _metric_status(reports: list[dict], expected: int, *, zero_denominator: bool = False) -> str:
    if not reports:
        return "unavailable"
    if any(row["status"] == "pending" for row in reports):
        return "pending" if len(reports) == expected and all(row["status"] == "pending" for row in reports) else "partial_window"
    if len(reports) != expected:
        return "partial_window"
    return "unavailable" if zero_denominator else "confirmed"


def build_candidates(pack: dict) -> list[dict]:
    request = pack["request"]
    signed = _signed_values(request)
    candidates = []
    for scope in pack["scopes"]:
        by_ad = defaultdict(list)
        for delivery in scope["deliveries"]:
            by_ad[delivery["ad_id"]].append(delivery)
        limits = {row["ad_id"]: row for row in scope["ad_limits"]}
        for ad_id, deliveries in by_ad.items():
            limit = limits.get(ad_id)
            outcome_rows = [r for d in deliveries for r in d["outcome_reports"]
                            if r["event"] == request["success_event"] and r["stage"] == "outcome"]
            secondary_rows = [r for d in deliveries for r in d["secondary_reports"]
                              if r["metric"] == request["secondary_metric"]]
            confirmed_outcome = [r for r in outcome_rows if r["status"] == "confirmed"]
            confirmed_secondary = [r for r in secondary_rows if r["status"] == "confirmed"]
            confirmed_ids = {r["delivery_id"] for r in confirmed_outcome}
            confirmed_spend = sum(Decimal(str(d["spend_usd"])) for d in deliveries
                                  if d["delivery_id"] in confirmed_ids)
            outcomes = sum(r["count"] for r in confirmed_outcome)
            numerator = sum(r["numerator"] for r in confirmed_secondary)
            denominator = sum(r["denominator"] for r in confirmed_secondary)
            outcome_status = _metric_status(outcome_rows, len(deliveries),
                                            zero_denominator=(confirmed_spend == 0))
            secondary_status = _metric_status(secondary_rows, len(deliveries),
                                              zero_denominator=(denominator == 0))
            rate = 100 * numerator / denominator if denominator else None
            operator = request["secondary_operator"]
            if operator not in ("<=", ">="):
                raise ValueError(f"{request['case_id']}: unsupported secondary operator {operator}")
            meets = None if secondary_status != "confirmed" else (
                rate <= request["secondary_limit_pct"] + 1e-10 if operator == "<="
                else rate >= request["secondary_limit_pct"] - 1e-10
            )
            cost = confirmed_spend / outcomes if outcomes else None
            value, value_source = _contribution(request, limit, ad_id, signed)
            incentive = Decimal(str(request["incentive_cost_usd"] or 0))
            unit_value = value - incentive if value is not None else None
            per_dollar_net = (Decimal(outcomes) * unit_value / confirmed_spend - 1
                              if unit_value is not None and confirmed_spend > 0 else None)
            primary = request["objective"]
            if primary == "cost_per_outcome":
                primary_value = _as_number(cost)
                unit = "USD"
                score = _as_number(Decimal(outcomes) / confirmed_spend) if confirmed_spend else None
            elif primary == "max_confirmed_outcomes":
                primary_value = outcomes if outcome_status == "confirmed" else None
                unit = "outcomes"
                score = _as_number(Decimal(outcomes) / confirmed_spend) if confirmed_spend else None
            elif primary == "net_value":
                primary_value = (_as_number(Decimal(outcomes) * unit_value - confirmed_spend)
                                 if unit_value is not None and outcome_status == "confirmed"
                                 and confirmed_spend > 0 else None)
                unit = "USD"
                score = _as_number(per_dollar_net)
            else:
                raise ValueError(f"{request['case_id']}: unsupported objective {primary}")

            ceilings = [money(value) for value in (
                scope["max_spend_usd"], limit["max_spend_usd"] if limit else None
            ) if value is not None]
            cap = min(ceilings, default=Decimal("0"))
            if limit:
                if limit["remaining_capacity"] is not None:
                    cap = min(cap, money(cost * limit["remaining_capacity"]) if cost is not None else Decimal("0"))
            reasons = []
            ad = deliveries[0]["ad"]
            if not scope["eligible"]:
                reasons.append("scope_ineligible")
            if not ceilings:
                reasons.append("no_approved_spend_ceiling")
            elif cap <= 0:
                reasons.append("no_spend_headroom")
            if not ad or ad["ad_source"] != "campaign" or ad["campaign_id"] != request["campaign_id"]:
                reasons.append("not_client_campaign_ad")
            if outcome_status != "confirmed" or outcomes <= 0 or confirmed_spend <= 0:
                reasons.append("primary_unconfirmed_or_zero")
            if meets is not True:
                reasons.append("secondary_pending_unavailable_or_outside_limit")
            if primary == "net_value" and (score is None or score <= 0):
                reasons.append("nonpositive_or_unknown_net_value")
            primary_status = outcome_status
            if primary_value is None and outcome_status == "confirmed":
                primary_status = "unavailable"
            candidates.append({
                "ad_variant_id": ad_id, "scope_id": scope["scope_id"],
                "scope_eligible": bool(scope["eligible"]),
                "source": ad["ad_source"] if ad else None,
                "delivery_ids": [d["delivery_id"] for d in deliveries],
                "historical_spend_usd": _as_number(confirmed_spend),
                "confirmed_outcomes": outcomes,
                "primary": {"name": primary, "value": primary_value, "unit": unit,
                            "status": primary_status, "confirmed_outcomes": outcomes,
                            "matched_spend_usd": _as_number(confirmed_spend)},
                "secondary": {"name": request["secondary_metric"], "value": rate,
                              "unit": "percent", "status": secondary_status,
                              "numerator": numerator if confirmed_secondary else None,
                              "denominator": denominator if confirmed_secondary else None,
                              "confidence_interval_95_pct": _wilson_95(numerator, denominator)
                              if secondary_status == "confirmed" else None,
                              "operator": operator, "limit": request["secondary_limit_pct"],
                              "meets_limit": meets},
                "cost_per_outcome_usd": _as_number(cost),
                "unit_contribution_usd": _as_number(unit_value),
                "net_value_per_dollar": _as_number(per_dollar_net),
                "score": score, "cap_usd": _as_number(cap),
                "indivisible_booking_usd": limit["max_spend_usd"]
                if limit and "indivisible booking" in limit["reason"].lower() else None,
                "source_ids": [d["delivery_id"] for d in deliveries]
                + [r["report_id"] for r in outcome_rows + secondary_rows]
                + ([limit["limit_id"]] if limit else [])
                + ([value_source] if value_source else []),
                "fundable": not reasons, "reasons": reasons,
            })
    return sorted(candidates, key=lambda c: (c["scope_id"], c["ad_variant_id"]))


def _minimum_outcomes(question: str) -> int:
    match = re.search(r"Require at least (\d+) confirmed outcomes", question, re.I)
    return int(match.group(1)) if match else 0


def _is_full_reservation(question: str) -> bool:
    return "full-budget alternatives" in question.lower()


def allocate(pack: dict, candidates: list[dict] | None = None) -> dict:
    request = pack["request"]
    candidates = build_candidates(pack) if candidates is None else candidates
    budget = money(request["budget_usd"])
    remaining = budget
    scope_caps = {s["scope_id"]: money(s["max_spend_usd"]) if s["max_spend_usd"] is not None
                  else budget for s in pack["scopes"]}
    minimum = _minimum_outcomes(request["question"])
    available = [c for c in candidates if c["fundable"] and c["confirmed_outcomes"] >= minimum]
    available.sort(key=lambda c: (-c["score"], c["scope_id"], c["ad_variant_id"]))
    allocations = []
    indivisible = any(c["indivisible_booking_usd"] is not None for c in candidates)
    if _is_full_reservation(request["question"]) or indivisible:
        # The signed reservation is indivisible. Compare projected whole outcomes
        # and net contribution at the reservation price, then book at most one.
        ranked = []
        for c in available:
            if indivisible and c["indivisible_booking_usd"] is None:
                continue
            price = (money(c["indivisible_booking_usd"])
                     if indivisible and c["indivisible_booking_usd"] is not None
                     else min(money(c["cap_usd"]), scope_caps[c["scope_id"]]))
            if (price <= 0 or price > budget or price > money(c["cap_usd"])
                    or price > scope_caps[c["scope_id"]] or c["historical_spend_usd"] <= 0):
                continue
            projected = math.floor(float(price) * c["confirmed_outcomes"] / c["historical_spend_usd"])
            unit = c["unit_contribution_usd"]
            net = Decimal(projected) * Decimal(str(unit)) - price if unit is not None else Decimal("-Infinity")
            c["booking_price_usd"] = _as_number(price)
            c["projected_outcomes_at_cap"] = projected
            c["projected_net_value_at_cap_usd"] = _as_number(net) if net.is_finite() else None
            if request["objective"] == "net_value":
                if net > 0:
                    ranked.append((net, c, price))
            elif request["objective"] == "max_confirmed_outcomes":
                ranked.append((Decimal(projected), c, price))
            else:
                ranked.append((Decimal(str(c["score"])), c, price))
        if ranked:
            _, winner, price = max(ranked, key=lambda x: (x[0], x[1]["score"], x[1]["scope_id"]))
            allocations.append({"ad_variant_id": winner["ad_variant_id"],
                                "scope": {"scope_id": winner["scope_id"]},
                                "allocation_usd": _as_number(price)})
            remaining -= price
    else:
        for c in available:
            amount = min(remaining, scope_caps[c["scope_id"]], money(c["cap_usd"]))
            if amount <= 0:
                continue
            allocations.append({"ad_variant_id": c["ad_variant_id"],
                                "scope": {"scope_id": c["scope_id"]},
                                "allocation_usd": _as_number(amount)})
            scope_caps[c["scope_id"]] -= amount
            remaining -= amount
            if remaining <= 0:
                break
    plan = {"case_id": request["case_id"], "allocations": allocations,
            "unallocated_budget_usd": _as_number(remaining), "candidates": candidates}
    plan["guardrails"] = check_guardrails(pack, plan)
    if not all(plan["guardrails"].values()):
        raise ValueError(f"{request['case_id']}: guardrail failure {plan['guardrails']}")
    return plan


def check_guardrails(pack: dict, plan: dict) -> dict[str, bool]:
    """Recheck G1 cutoff, G2 eligibility, G3 caps, G4 budget, G5 secondary."""
    request = pack["request"]
    cutoff = request["as_of"]
    # Rebuild from the source pack: callers cannot make an invalid allocation
    # pass by altering the candidate's claimed cap or secondary status.
    candidates = {(c["ad_variant_id"], c["scope_id"]): c for c in build_candidates(pack)}
    scopes = {s["scope_id"]: s for s in pack["scopes"]}
    cutoff_ok = all(
        d["delivery_date"] <= cutoff and all(
            r["reported_on"] <= cutoff for field in ("outcome_reports", "secondary_reports", "video_segments")
            for r in d[field])
        for s in pack["scopes"] for d in s["deliveries"]
    ) and all(r["reported_on"] <= cutoff for r in pack["comparisons"])
    cutoff_ok = cutoff_ok and all(
        l["reported_on"] <= cutoff and l["effective_on"] <= cutoff
        for s in pack["scopes"] for l in s["ad_limits"])
    eligibility_ok = True
    caps_ok = True
    secondary_ok = True
    spent_by_scope = defaultdict(lambda: Decimal("0"))
    spent_by_pair = defaultdict(lambda: Decimal("0"))
    total = Decimal("0")
    for line in plan["allocations"]:
        key = (line["ad_variant_id"], line["scope"]["scope_id"])
        candidate = candidates.get(key)
        amount = money(line["allocation_usd"])
        total += amount
        spent_by_scope[key[1]] += amount
        spent_by_pair[key] += amount
        if candidate is None or not candidate["scope_eligible"] or candidate["source"] != "campaign" or not candidate["fundable"]:
            eligibility_ok = False
        if candidate is None or amount <= 0 or spent_by_pair[key] > money(candidate["cap_usd"]):
            caps_ok = False
        if candidate is None or candidate["secondary"]["meets_limit"] is not True:
            secondary_ok = False
    budget = money(request["budget_usd"])
    for scope_id, amount in spent_by_scope.items():
        scope = scopes.get(scope_id)
        if scope is None or amount > (money(scope["max_spend_usd"])
                                      if scope["max_spend_usd"] is not None else budget):
            caps_ok = False
    indivisible = any(c["indivisible_booking_usd"] is not None for c in candidates.values())
    if (_is_full_reservation(request["question"]) or indivisible) and len(plan["allocations"]) > 1:
        caps_ok = False
    if indivisible:
        for line in plan["allocations"]:
            key = (line["ad_variant_id"], line["scope"]["scope_id"])
            candidate = candidates.get(key)
            if candidate is None or candidate["indivisible_booking_usd"] is None or money(line["allocation_usd"]) != money(candidate["indivisible_booking_usd"]):
                caps_ok = False
    balance = money(plan["unallocated_budget_usd"])
    return {"G1_cutoff": cutoff_ok, "G2_eligibility": eligibility_ok,
            "G3_caps": caps_ok, "G4_budget": total + balance == budget
            and total >= 0 and balance >= 0, "G5_secondary": secondary_ok}


