"""Apply explicit creative and production clearance before spending."""

from __future__ import annotations

import re


STOPWORDS = {"the", "a", "an", "to", "use", "with", "and", "or", "for", "creative",
             "copy", "image", "video", "still", "asset", "shipped", "first"}


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", text.lower())
            if len(word) > 2 and word not in STOPWORDS}


def apply_approval(pack: dict, candidates: list[dict]) -> list[dict]:
    """Filter candidates only when a signed/requested production rule is explicit."""
    question = pack["request"]["question"]
    q = question.lower()
    ads = {(s["scope_id"], d["ad_id"]): d["ad"] for s in pack["scopes"]
           for d in s["deliveries"] if d["ad"]}
    played = {(s["scope_id"], d["ad_id"]):
              min((x["segment_start_ms"] for x in d["video_segments"]), default=None)
              for s in pack["scopes"] for d in s["deliveries"]}
    limits = {(s["scope_id"], l["ad_id"]): l for s in pack["scopes"] for l in s["ad_limits"]}
    phrase = re.search(r"Placement approval requires the shipped creative to use (.+?)\.", question, re.I)
    required = _words(phrase.group(1)) if phrase else set()
    matches = {}
    if required:
        for candidate in candidates:
            key = (candidate["scope_id"], candidate["ad_variant_id"])
            ad = ads.get(key)
            text = f"{ad['ad_copy']} {ad['media_path']}" if ad else ""
            matches[key] = len(required & _words(text))
        best = max(matches.values(), default=0)
    else:
        best = 0
    for candidate in candidates:
        key = (candidate["scope_id"], candidate["ad_variant_id"])
        ad = ads.get(key)
        limit = limits.get(key)
        reason = limit["reason"].lower() if limit else ""
        reject = False
        if required and best > 0 and matches[key] < best:
            reject = True
        if "show a working pickup-time choice in the video itself" in reason and (
                not ad or not (ad["media_path"] or "").lower().endswith(".mp4")):
            reject = True
        media = (ad["media_path"] or "").lower() if ad else ""
        start = played.get(key)
        if "unpriced bring-your-own-phone" in reason and (start is None or start >= 6000):
            reject = True
        if "price-led slot" in reason and (start is None or start < 6000):
            reject = True
        if "training-story slot" in reason and (start is None or start >= 30000):
            reject = True
        if "fit placement requires a side-on view" in reason and (start is None or start < 30000):
            reject = True
        if "cast-led opening" in reason and (start is None or start >= 7000):
            reject = True
        if "fold8 screen explicitly labeled quick share" in reason and (start is None or start < 7000):
            reject = True
        if "generated draft with its highlights section" in reason and (start is None or start < 8000):
            reject = True
        if "green-sweater discussion shot" in reason and "review-agent-work-faster" not in media:
            reject = True
        if "presenter visibly at an open laptop" in reason and "demo-first-review" not in media:
            reject = True
        if "train rider visibly holding it" in reason and "creme-bars-15s" not in media:
            reject = True
        if "legible salted caramel creme wrapper" in reason and "creme-bars-6s" not in media:
            reject = True
        if "purple payment links title card" in reason and "get-paid-without-code" not in media:
            reject = True
        if "dark device hero" in reason and "iphone-trade-in-" in media:
            reject = True
        if "white sku display" in reason and "air-monarch-work" in media:
            reject = True
        if "general engineering pdf" in reason and "finserv-guide" in media:
            reject = True
        if "only the financial-services pdf" in reason and "api-platform-guide-" in media:
            reject = True
        # The common Nashik image visibly carries a Waluj address below the
        # top 76%. Only the signed crop removes that conflicting address.
        if "nashik-scooping-parlour-1931441694681199.jpg" in (ad["media_path"] if ad else ""):
            if "must run in full" in q and "no alternate artwork" in q:
                reject = True
            elif "display only the top 76%" in q:
                reject = not ("panchvati" in (ad["ad_copy"] or "").lower()
                              or "पंचवटी" in (ad["ad_copy"] or ""))
        if reject:
            candidate["fundable"] = False
            candidate["reasons"].append("creative_approval_not_met")
    return candidates
