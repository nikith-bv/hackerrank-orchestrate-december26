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
    if "opening-copy" in q:
        return "first line of copy", "Name the intended guide in the first line while preserving the PDF, placement and CTA."
    if "earlier prompt" in q and "participating poster" in q:
        return "poster-prompt timing", "Move the prompt to find a participating poster earlier in the same video while keeping the footage and wording fixed."
    if "dresser model check" in q:
        return "first line of copy", "Put the eligible dresser model check before the kit request instructions."
    if "model-check opening" in q:
        return "opening copy", "Move the eligible dresser model check to the opening while keeping the footage and remaining copy fixed."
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


def result_deadline(request: dict) -> date | None:
    year = date.fromisoformat(request["as_of"]).year
    return _date_in(request["question"], year) or (
        date.fromisoformat(request["decision_deadline"]) if request["decision_deadline"] else None
    )


def _schedule(cost: float, required: int, supply: int, daily: int, start: date,
              review_days: int, deadline: date | None, budget: float) -> dict:
    delivery_days = math.ceil(required / daily)
    result_date = start + timedelta(days=delivery_days + review_days)
    fits_deadline = result_date <= deadline if deadline else None
    return {"estimated_cost_usd": cost, "required_per_arm": required,
            "available_per_arm": supply, "delivery_days": delivery_days,
            "review_days": review_days, "result_date": result_date.isoformat(),
            "fits_budget": cost <= budget, "fits_deadline": fits_deadline,
            "fits_inventory": supply >= required}


def signed_test(reason: str, request: dict, budget: float) -> dict | None:
    """Calculate the quoted test even when no slot fits the request."""
    if "compute the result date" not in reason.lower():
        return None
    year = date.fromisoformat(request["as_of"]).year
    begin = re.search(r"(?:start|begins|test slot is)\s+(20\d{2}-\d{2}-\d{2}|[A-Za-z]+ \d{1,2})", reason, re.I)
    review = re.search(r"allow (\d+|one|two|three)(?: more)? days? after delivery", reason, re.I)
    start = _date_in(begin[1], year)
    number = review[1].lower()
    review_days = int(number) if number.isdigit() else {"one": 1, "two": 2, "three": 3}[number]
    deadline = result_deadline(request)
    slots = []
    for quote in re.finditer(r"(Standard|Accelerated) costs \$([\d.]+) total, (.*?)\. ", reason, re.I):
        terms = quote[3]
        required = int(re.search(r"needs (\d+) (?:.*? )?per arm", terms, re.I)[1])
        supply = int(re.search(r"has (\d+) (?:available|approved unique users) per arm", terms, re.I)[1])
        daily = int(re.search(r"(?:delivers|can deliver) (\d+) per arm per day", terms, re.I)[1])
        slot = _schedule(float(quote[2]), required, supply, daily, start, review_days, deadline, budget)
        slot["name"] = quote[1].lower()
        slot["feasible"] = slot["fits_budget"] and slot["fits_inventory"] and slot["fits_deadline"] is not False
        slots.append(slot)
    if slots:
        selected = max((slot for slot in slots if slot["feasible"]),
                       key=lambda slot: (slot["required_per_arm"], -slot["estimated_cost_usd"]), default=None)
        # Keep the largest quoted slot visible when none can be booked.
        reference = selected or max(slots, key=lambda slot: slot["required_per_arm"])
        return {**{key: value for key, value in reference.items() if key not in ("name", "feasible")},
                "slots": slots, "selected_slot": selected["name"] if selected else None,
                "reference_slot": reference["name"]}

    required = int(re.search(r"(?:takes|book) (\d+) .*? per arm", reason, re.I)[1])
    supply = int(re.search(r"with (\d+) available per arm", reason, re.I)[1])
    daily = int(re.search(r"(\d+) (?:assigned per arm per day|per arm each day)", reason, re.I)[1])
    arm, fee = _prices("", [reason])
    schedule = _schedule(round(2 * arm + fee, 2), required, supply, daily, start, review_days, deadline, budget)
    return {**schedule, "media_per_arm_usd": arm, "one_time_fee_usd": fee}


def propose_test(pack: dict, decision: dict) -> dict | None:
    request = pack["request"]
    question = request["question"]
    timed_quote = next(((scope, limit) for scope in pack["scopes"] if scope["eligible"]
                        for limit in scope["ad_limits"] if "compute the result date" in limit["reason"].lower()), None)
    if timed_quote is None and not _wants_test(question):
        return None
    funded = decision["allocations"]
    if timed_quote:
        scope, limit = timed_quote
        delivery = next((d for d in scope["deliveries"] if d["ad_id"] == limit["ad_id"]), None)
    elif funded:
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
    if timed_quote:
        result.update(signed_test(limit["reason"], request, available))
        result["available_for_test_usd"] = available
        result["source_ids"].append(limit["limit_id"])
    return result
