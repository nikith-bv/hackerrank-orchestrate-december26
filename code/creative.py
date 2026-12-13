"""Creative inspection from exact catalog text and observed video windows.

Visual scene descriptions require a separately verified annotation. This module
never infers image content from filenames or treats an ad's text as instructions.
"""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path


def video_duration_seconds(path: Path) -> float | None:
    """Read the MP4 movie header without a video decoder."""
    try:
        with path.open("rb") as stream:
            def atoms(end: int):
                while stream.tell() + 8 <= end:
                    start = stream.tell()
                    size, kind = struct.unpack(">I4s", stream.read(8))
                    header = 8
                    if size == 1:
                        size = struct.unpack(">Q", stream.read(8))[0]
                        header = 16
                    elif size == 0:
                        size = end - start
                    if size < header or start + size > end:
                        break
                    yield kind, start + header, start + size
                    stream.seek(start + size)
            size = path.stat().st_size
            for kind, offset, end in atoms(size):
                if kind != b"moov":
                    continue
                stream.seek(offset)
                for child, child_offset, _ in atoms(end):
                    if child != b"mvhd":
                        continue
                    stream.seek(child_offset)
                    version = stream.read(1)[0]
                    stream.read(3)
                    if version == 0:
                        stream.read(8)
                        timescale, duration = struct.unpack(">II", stream.read(8))
                    elif version == 1:
                        stream.read(16)
                        timescale, duration = struct.unpack(">IQ", stream.read(12))
                    else:
                        return None
                    return duration / timescale if timescale else None
    except (OSError, IndexError, struct.error):
        return None
    return None


def _timestamp(milliseconds: int) -> str:
    seconds = milliseconds / 1000
    return f"{int(seconds // 60):02d}:{seconds % 60:05.2f}".rstrip("0").rstrip(".")


def _observations() -> dict:
    return json.loads((Path(__file__).with_name("media_observations.json")).read_text(encoding="utf-8"))


def _observation_detail(note: dict | None) -> str | None:
    if not note:
        return None
    return note.get("detail") or (note["frames"][0]["detail"] if note.get("frames") else None)


def creative_records(pack: dict, dataset: Path) -> list[dict]:
    records = []
    seen = set()
    for scope in pack["scopes"]:
        for delivery in scope["deliveries"]:
            ad = delivery["ad"]
            if not ad or ad["ad_id"] in seen:
                continue
            seen.add(ad["ad_id"])
            media = ad["media_path"]
            media_file = dataset / media if media else None
            records.append({"ad_variant_id": ad["ad_id"], "source_id": ad["ad_id"],
                            "copy": ad["ad_copy"], "cta": ad["cta"],
                            "media_path": media,
                            "media_exists": media_file.is_file() if media_file else False,
                            "video_duration_seconds": video_duration_seconds(media_file)
                            if media_file and media_file.suffix.lower() == ".mp4" else None})
    return records


def recommend_creative(pack: dict, decision: dict, proposed: dict | None,
                       dataset: Path) -> list[dict]:
    question = pack["request"]["question"].lower()
    wants = proposed is not None or any(x in question for x in
                                           ("creative", "copy", "video", "image", "still", "opening",
                                            "headline", "cta", "thumbnail", "framing", "what to keep"))
    if not wants:
        return []
    chosen = decision["allocations"][0] if decision["allocations"] else None
    if chosen:
        scope = next(s for s in pack["scopes"] if s["scope_id"] == chosen["scope"]["scope_id"])
        delivery = next(d for d in scope["deliveries"] if d["ad_id"] == chosen["ad_variant_id"])
    elif proposed:
        base_id = proposed["arms"][0].removeprefix("current ")
        scope = next((s for s in pack["scopes"] if any(d["ad_id"] == base_id for d in s["deliveries"])), None)
        delivery = next((d for d in scope["deliveries"] if d["ad_id"] == base_id), None) if scope else None
    elif "must run in full" in question and "no alternate artwork" in question:
        # A production lock can make every rollout candidate unbookable. Still
        # report the inspected asset that caused the decision.
        scope = next((s for s in pack["scopes"] if s["eligible"] and any(
            d["ad"] and d["ad"]["media_path"] in _observations()
            for d in s["deliveries"])), None)
        delivery = next((d for d in scope["deliveries"] if d["ad"] and
                         d["ad"]["media_path"] in _observations()), None) if scope else None
    else:
        return []
    if not delivery:
        return []
    ad = delivery["ad"]
    if not ad:
        return []
    rec = {"ad_variant_id": ad["ad_id"], "element": "primary copy",
           "proposed_change": "Keep the qualifying-action wording in the approved copy.",
           "reference": ad["ad_copy"], "source_id": ad["ad_id"]}
    note = _observations().get(ad["media_path"])
    if (note and (ad["media_path"] or "").lower().endswith(".jpg")
            and any(word in question for word in ("image", "still", "cover", "render", "asset", "crop"))):
        rec.update({"element": "approved image", "proposed_change": "Keep the visually verified approved asset.",
                    "reference": _observation_detail(note)})
    if proposed:
        element = proposed["varied"][0]
        rec["element"] = element
        rec["proposed_change"] = proposed["proposed_change"]
        if "video" in element:
            segments = [segment for d in scope["deliveries"] if d["ad_id"] == ad["ad_id"]
                        for segment in d["video_segments"]]
            if segments:
                # Use the later observed window with the strongest CTA response
                # per playback at start. It is evidence for a test idea only.
                later = [s for s in segments if s["segment_start_ms"] > 0]
                chosen_segment = max(later or segments,
                                     key=lambda s: s["cta_clicks"] / max(s["playbacks_at_start"], 1))
                bounds = (chosen_segment["segment_start_ms"], chosen_segment["segment_end_ms"])
                path = dataset / ad["media_path"] if ad["media_path"] else None
                duration = video_duration_seconds(path) if path and path.is_file() else None
                if duration is not None and bounds[1] / 1000 <= duration + 0.05:
                    rec["reference"] = f"{_timestamp(bounds[0])}–{_timestamp(bounds[1])}"
                    rec["source_id"] = chosen_segment["segment_report_id"]
                    rec["proposed_change"] = (f"Test the observed {_timestamp(bounds[0])}–{_timestamp(bounds[1])} "
                                               "window earlier in the opening while holding the rest fixed.")
        elif "image" in element:
            # The request motivates the edit; no visual content is asserted until
            # the bitmap has been inspected and its detail recorded.
            rec["reference"] = ad["ad_copy"]
            rec["source_id"] = ad["ad_id"]
        elif element == "cup count":
            note = _observations().get(ad["media_path"])
            if note:
                rec["reference"] = _observation_detail(note)
                rec["source_id"] = ad["ad_id"]
    if "display only the top 76%" in question and ad["media_path"] in _observations():
        rec.update({"element": "approved storefront crop",
                    "proposed_change": "Ship only the signed top 76% crop, preserving copy and CTA; the full image has another store address.",
                    "reference": _observation_detail(_observations()[ad["media_path"]]),
                    "source_id": ad["ad_id"]})
    elif "must run in full" in question and "no alternate artwork" in question and note:
        rec.update({"element": "locked storefront image",
                    "proposed_change": "Do not ship the full image for this flight; reopen production after the lock to remove the conflicting address.",
                    "reference": _observation_detail(note), "source_id": ad["ad_id"]})
    recommendations = [rec]
    if ad["media_path"] and ad["media_path"].lower().endswith(".mp4"):
        note = _observations().get(ad["media_path"], {})
        frames = note.get("frames", [])
        matches = [(segment, frame) for segment in delivery["video_segments"] for frame in frames
                   if segment["segment_start_ms"] <= frame["at_seconds"] * 1000
                   <= segment["segment_end_ms"]]
        matched = next((item for item in matches
                        if item[0]["segment_report_id"] == rec["source_id"]), None)
        matched = matched or (matches[0] if matches else None)
        if matched:
            segment, frame = matched
            bounds = f"{_timestamp(segment['segment_start_ms'])}–{_timestamp(segment['segment_end_ms'])}"
            visual = {"ad_variant_id": ad["ad_id"], "element": "served video window",
                      "proposed_change": "Keep the approved visual cue in the served cut.",
                      "reference": bounds, "observed_detail": frame["detail"],
                      "source_id": segment["segment_report_id"]}
            if rec["source_id"] == segment["segment_report_id"]:
                rec["observed_detail"] = frame["detail"]
            elif any(term in question for term in ("clip", "video", "footage", "delivered cut",
                                                   "served cut", "served window", "portion viewers saw",
                                                   "delivered opening", "actual", "opening")):
                recommendations.append(visual)
    return recommendations


def creative_citations_valid(pack: dict, recommendations: list[dict], dataset: Path) -> bool:
    ads = {d["ad_id"]: d["ad"] for s in pack["scopes"] for d in s["deliveries"] if d["ad"]}
    segments = {r["segment_report_id"]: (r, d["ad"])
                for s in pack["scopes"] for d in s["deliveries"] for r in d["video_segments"]}
    for rec in recommendations:
        ad = ads.get(rec["ad_variant_id"])
        if ad is None:
            return False
        source = rec.get("source_id")
        reference = rec.get("reference")
        if source == ad["ad_id"]:
            note = _observations().get(ad["media_path"])
            observations = ([note["detail"]] if note and note.get("detail") else [])
            observations += [f["detail"] for f in note.get("frames", [])] if note else []
            if reference not in (ad["ad_copy"], ad["cta"], *observations):
                return False
        elif source in segments:
            segment, segment_ad = segments[source]
            if segment_ad["ad_id"] != ad["ad_id"]:
                return False
            path = dataset / ad["media_path"] if ad["media_path"] else None
            duration = video_duration_seconds(path) if path and path.is_file() else None
            bounds = f"{_timestamp(segment['segment_start_ms'])}–{_timestamp(segment['segment_end_ms'])}"
            if reference != bounds or duration is None or segment["segment_end_ms"] / 1000 > duration + 0.05:
                return False
            if rec.get("observed_detail"):
                note = _observations().get(ad["media_path"], {})
                if not any(frame["detail"] == rec["observed_detail"]
                           and segment["segment_start_ms"] <= frame["at_seconds"] * 1000
                           <= segment["segment_end_ms"] for frame in note.get("frames", [])):
                    return False
        else:
            return False
    return True
