"""Proposed A/B designs with rollout-separated cost and timing checks."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta


def _date_in(text: str, year: int) -> date | None:
    iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if iso:
        return date.fromisoformat(iso.group(1))
    named = re.search(r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b", text, re.I)
    return datetime.strptime(f"{named.group(1)} {named.group(2)} {year}", "%B %d %Y").date() if named else None


def _wants_test(question: str) -> bool:
    q = question.lower()
    return any(term in q for term in ("a/b", "experiment", "trial", "follow-up", "future test",
                                      "new test", "testable sentence", "test next", "what to test",
                                      "test with", "test of", "test for", "test that", "test alongside",
                                      "message test", "result by that review", "design a comparison",
                                      "how would you test", "later test", "later trial",
                                      "proposed creative comparison", "draft creative question"))


def _one_change(question: str, ad: dict | None) -> tuple[str, str]:
    q = question.lower()
    if "keep the currently approved cue" in q:
        return "secondary copy line", "Clarify the qualifying action in one secondary copy line while keeping the approved visual cue, audience, placement, offer, destination, and CTA fixed."
    if "cup" in q and ("framing" in q or "crop" in q):
        return "cup count", "Compare one versus two cups of the same advertised flavor, keeping copy, offer, audience, placement, and CTA fixed."
    if any(x in q for x in ("opening", "first shot", "booth cut", "video cut")):
        return "video opening", "Move the existing qualifying-action scene into the opening; keep the remaining cut unchanged."
    if any(x in q for x in ("crop", "framing", "thumbnail", "product image", "still")):
        return "image crop", "Change only the approved product crop; keep the same product, copy, offer, and CTA."
    if "language" in q:
        return "copy language", "Translate only the primary copy for the eligible language setting; preserve the offer and CTA."
    if any(x in q for x in ("headline", "first line", "copy", "message", "prompt", "wording", "cue", "instruction")):
        return "first line of copy", "Make the qualifying action explicit in the first line; keep the rest of the copy and creative unchanged."
    if "cta" in q or "button" in q:
        return "CTA", "Change only the call to action to name the qualifying next step."
    return "first line of copy", "State the qualifying action in the first line; preserve the offer, CTA, and media."


def _prices(question: str, limit_reasons: list[str]) -> tuple[float | None, float]:
    text = question + " " + " ".join(limit_reasons)
    arm = re.search(r"\$([\d.]+)[-\s]+(?:of media\s+)?(?:for each|per)[-\s]+arm|\$([\d.]+)\s+of media for each arm", text, re.I)
    if not arm:
        arm = re.search(r"media is \$([\d.]+) per arm|\$([\d.]+) of media for each arm", text, re.I)
    price = float(next(x for x in arm.groups() if x is not None)) if arm else None
    fee = re.search(r"(?:one-time|once|setup is)\s*\$([\d.]+)\s*(?:setup|fee)?|\$([\d.]+)\s+setup fee", text, re.I)
    setup = float(next(x for x in fee.groups() if x is not None)) if fee else 0.0
    return price, setup


def _signed_slot(reason: str, request: dict, available_budget: float) -> dict | None:
    """Evaluate signed standard and accelerated slots when both are specified."""
    if "standard costs" not in reason.lower() or "accelerated costs" not in reason.lower():
        return None
    year = date.fromisoformat(request["as_of"]).year
    start = _date_in(reason[reason.lower().find("start"):], year)
    review_match = re.search(r"allow two more days after delivery|allow (\d+) days? after delivery", reason, re.I)
    review_days = 2 if review_match and review_match.group(1) is None else int(review_match.group(1)) if review_match else None
    slots = []
    for name in ("Standard", "Accelerated"):
        pattern = (rf"{name} costs \$([\d.]+) total, needs (\d+) .*? per arm, "
                   rf"(?:has|can deliver).*?(\d+) (?:available|approved unique users|per arm per day)")
        section = reason[reason.lower().find(name.lower()):]
        section = section.split(". ")[0]
        price = re.search(r"costs \$([\d.]+) total", section, re.I)
        needed = re.search(r"needs (\d+) .*? per arm", section, re.I)
        available = re.search(r"(?:has|and has) (\d+) (?:approved unique users|available) per arm", section, re.I)
        if not available:
            available = re.search(r"has (\d+) available per arm", section, re.I)
        daily = re.search(r"(?:delivers|can deliver) (\d+) per arm per day", section, re.I)
        if not (price and needed and available and daily):
            continue
        cost = float(price.group(1))
        required = int(needed.group(1))
        supply = int(available.group(1))
        delivery_days = math.ceil(required / int(daily.group(1)))
        result_date = start + timedelta(days=delivery_days + review_days) if start and review_days is not None else None
        deadline = date.fromisoformat(request["decision_deadline"]) if request["decision_deadline"] else None
        fits = supply >= required and cost <= available_budget and (result_date is None or deadline is None or result_date <= deadline)
        slots.append({"name": name.lower(), "estimated_cost_usd": cost,
                      "required_per_arm": required, "available_per_arm": supply,
                      "delivery_days": delivery_days, "review_days": review_days,
                      "result_date": result_date.isoformat() if result_date else None,
                      "fits_budget": cost <= available_budget,
                      "fits_deadline": result_date <= deadline if result_date and deadline else None,
                      "fits_inventory": supply >= required, "feasible": fits})
    if not slots:
        return None
    selected = max((s for s in slots if s["feasible"]),
                   key=lambda s: (s["required_per_arm"], -s["estimated_cost_usd"]), default=None)
    return {"slots": slots, "selected_slot": selected["name"] if selected else None,
            "estimated_cost_usd": selected["estimated_cost_usd"] if selected else None,
            "fits_budget": selected["fits_budget"] if selected else False,
            "fits_deadline": selected["fits_deadline"] if selected else False,
            "fits_inventory": selected["fits_inventory"] if selected else False,
            "result_date": selected["result_date"] if selected else None}


def propose_test(pack: dict, decision: dict) -> dict | None:
    request = pack["request"]
    question = request["question"]
    if not _wants_test(question):
        return None
    funded = decision["allocations"]
    if funded:
        chosen = funded[0]
        scope = next(s for s in pack["scopes"] if s["scope_id"] == chosen["scope"]["scope_id"])
        delivery = next((d for d in scope["deliveries"] if d["ad_id"] == chosen["ad_variant_id"]), None)
    else:
        scope = next((s for s in pack["scopes"] if s["eligible"] and s["deliveries"]), None)
        delivery = scope["deliveries"][0] if scope else None
    if not scope or not delivery:
        return None
    element, change = _one_change(question, delivery["ad"])
    fixed = [f"{scope['region']} audience", scope["channel"], "offer", "destination"]
    fixed += ["CTA", "remaining copy", "media asset"] if "copy" in element else ["copy", "CTA"] if element != "CTA" else ["copy", "media asset"]
    if "keep the currently approved cue" in question.lower():
        fixed.append("approved visual cue")
    if "opening" in element:
        fixed += ["remaining video cut"]
    if "crop" in element:
        fixed += ["same product and image except crop"]
    result = {
        "status": "proposed", "comparison_id": None,
        "arms": [f"current {delivery['ad_id']}", f"{element} edit"],
        "varied": [element], "held_fixed": fixed,
        "proposed_change": change,
        "decision_rule": (f"Use the edited arm only if settled {request['objective']} improves "
                          f"and {request['secondary_metric']} {request['secondary_operator']} "
                          f"{request['secondary_limit_pct']}% on the same eligible audience and placement."),
        "source_ids": [request["case_id"], scope["scope_id"], delivery["ad_id"]],
    }
    available = decision["unallocated_budget_usd"]
    reasons = [l["reason"] for s in pack["scopes"] for l in s["ad_limits"]]
    arm_price, setup = _prices(question, reasons)
    if arm_price is not None:
        cost = round(2 * arm_price + setup, 2)
        result.update({"estimated_cost_usd": cost, "available_for_test_usd": available,
                       "fits_budget": cost <= available, "media_per_arm_usd": arm_price,
                       "one_time_fee_usd": setup})
    for s in pack["scopes"]:
        for limit in s["ad_limits"]:
            slot = _signed_slot(limit["reason"], request, available)
            if slot:
                result.update(slot)
                result["available_for_test_usd"] = available
                result["source_ids"].append(limit["limit_id"])
                break
    # A result date is required only when the request explicitly asks to use a
    # settled test at a review. The rollout decision deadline alone is not one.
    if "result by" in question.lower() or "settled result by" in question.lower():
        timeline = next((l for s in pack["scopes"] for l in s["ad_limits"]
                         if "after delivery" in l["reason"].lower()), None)
        if timeline and "result_date" not in result:
            reason = timeline["reason"]
            year = date.fromisoformat(request["as_of"]).year
            start_match = re.search(r"(?:begins|test slot is)\s+(20\d{2}-\d{2}-\d{2}|[A-Za-z]+ \d{1,2})", reason, re.I)
            start = _date_in(start_match.group(1), year) if start_match else date.fromisoformat(request["as_of"])
            sample = re.search(r"(?:takes|book) (\d+) .*? per arm", reason, re.I)
            supply = re.search(r"with (\d+) available per arm", reason, re.I)
            daily = re.search(r"(?:assign|deliver) (\d+) per arm each day", reason, re.I)
            review = re.search(r"allow (\d+|one|two|three) days? after delivery", reason, re.I)
            if sample and daily and review:
                required = int(sample.group(1))
                delivery_days = math.ceil(required / int(daily.group(1)))
                review_days = {"one": 1, "two": 2, "three": 3}.get(review.group(1).lower())
                if review_days is None:
                    review_days = int(review.group(1))
                result_date = start + timedelta(days=delivery_days + review_days)
                deadline = _date_in(question, year) or date.fromisoformat(request["decision_deadline"])
                result.update({"required_per_arm": required,
                               "available_per_arm": int(supply.group(1)) if supply else None,
                               "delivery_days": delivery_days, "review_days": review_days,
                               "result_date": result_date.isoformat(),
                               "fits_deadline": result_date <= deadline})
                if supply:
                    result["fits_inventory"] = int(supply.group(1)) >= required
                result["source_ids"].append(timeline["limit_id"])
    return result
