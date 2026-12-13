"""Run the independent evaluator on generated per-case plans."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))

from evidence import EvidenceRepository  # Agent under evaluation; never used by RawEvaluator.
from reasoning import complete_plan
from evaluation.evaluate import DATASET, JSON_FIELDS, RawEvaluator, validate_output_csv
from evaluation.visual_verify import claims_for_plan, verify
from evaluation.usage import aggregate, write_report as write_usage_report


def write_report(results: list[dict], path: Path, label: str,
                 visual_findings: list[dict] | None = None) -> None:
    counts = Counter(result["verdict"] for result in results)
    lines = [f"# {label} independent evaluation", "",
             f"Cases: {len(results)}. PASS: {counts['PASS']}; WARN: {counts['WARN']}; FAIL: {counts['FAIL']}.", "",
             "Visual claims are independently classified as verified, contradicted, or uncertain when --vision-api is used. An unresolved claim remains WARN.", "",
             "| Case ID | Verdict | Failed checks | Warnings | Trace steps |",
             "| --- | --- | --- | --- | --- |"]
    for result in results:
        cells = [result["case_id"], result["verdict"],
                 ", ".join(result["failures"]) or "—",
                 ", ".join(result["warnings"]) or "—",
                 ", ".join(result["trace_steps"]) or "—"]
        lines.append("| " + " | ".join(str(value).replace("|", "\\|") for value in cells) + " |")
    if visual_findings:
        lines += ["", "## Visual findings requiring attention", "",
                  "| Case ID | Classification | Step 3 claim | Independent visual finding | Source time (s) |",
                  "| --- | --- | --- | --- | ---: |"]
        for finding in visual_findings:
            cells = [finding["case_id"], finding["verdict"], finding["claim"],
                     finding["supporting_detail"], finding.get("frame_seconds")]
            lines.append("| " + " | ".join(str(value).replace("|", "\\|").replace("\n", " ")
                                         for value in cells) + " |")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def read_plans(path: Path) -> dict[str, dict]:
    plans = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            plan = {field: json.loads(row[field]) for field in JSON_FIELDS}
            plan.update(case_id=row["case_id"], rationale=row["rationale"],
                        unallocated_budget_usd=row["unallocated_budget_usd"])
            plans[row["case_id"]] = plan
    return plans


def main() -> None:
    parser = argparse.ArgumentParser(description="Independently evaluate campaign plans")
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--requests", default="marketing_requests.csv")
    parser.add_argument("--case")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--output", type=Path, help="evaluate an existing output CSV instead of generating plans")
    parser.add_argument("--vision-api", action="store_true",
                        help="independently inspect visual claims through the OpenAI API")
    parser.add_argument("--vision-results", type=Path,
                        help="replay a previous Step 4 API verdict file without new model calls")
    parser.add_argument("--vision-cache", type=Path,
                        default=CODE.parent / "media-review" / "evaluator-cache")
    parser.add_argument("--vision-run-dir", type=Path,
                        help="directory for this evaluator run's model-call and claim records")
    parser.add_argument("--usage-report", type=Path,
                        default=CODE / "evaluation" / "usage_report.md")
    args = parser.parse_args()
    if args.vision_api and args.vision_results:
        parser.error("use --vision-api or --vision-results, not both")
    with RawEvaluator(args.dataset, args.requests) as judge:
        case_ids = [args.case] if args.case else sorted(judge.requests)
        if args.output:
            problems = validate_output_csv(args.output, set(judge.requests))
            if problems:
                parser.error("output CSV failed schema/coverage: " + ", ".join(problems[:10]))
            plans = read_plans(args.output)
        else:
            with EvidenceRepository(args.dataset, args.requests) as agent:
                plans = {case_id: complete_plan(agent.get_case(case_id), agent.dataset)
                         for case_id in case_ids}
        vision_counts = None
        visual_findings = []
        run_dir = None
        if args.vision_api or args.vision_results:
            run_id = datetime.now(timezone.utc).strftime("eval-%Y%m%dT%H%M%S%fZ")
            claims = [claim for case_id in case_ids
                      for claim in claims_for_plan(plans[case_id], judge._case(case_id), judge.dataset)]
            if args.vision_results:
                run_dir = args.vision_results.parent
                verified = [json.loads(line) for line in args.vision_results.read_text(encoding="utf-8").splitlines()
                            if line.strip()]
                if {row["claim_id"] for row in verified} != {claim["claim_id"] for claim in claims}:
                    parser.error("vision results do not match current plan claims")
            else:
                run_dir = args.vision_run_dir or CODE.parent / "media-review" / "evaluator-runs" / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                with (run_dir / "claims.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
                    for claim in claims:
                        stream.write(json.dumps(claim, ensure_ascii=False, separators=(",", ":")) + "\n")
                verified = verify(claims, judge.dataset, args.vision_cache, run_dir / "model_calls.jsonl")
            judge.visual_results = {row["claim_id"]: row for row in verified}
            by_claim = defaultdict(list)
            for claim in claims:
                by_claim[claim["claim_id"]].append(claim)
            unresolved = {row["claim_id"]: row for row in verified if row["verdict"] != "verified"}
            visual_findings = [{**claim, **row} for claim_id, row in unresolved.items()
                               for claim in by_claim[claim_id]]
            vision_counts = dict(Counter(row["verdict"] for row in verified))
            if args.vision_api:
                with (run_dir / "visual_verdicts.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
                    for row in verified:
                        stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                event_path = run_dir / "model_calls.jsonl"
                events = ([json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
                          if event_path.is_file() else [])
                write_usage_report(aggregate(events, len(case_ids)), args.usage_report,
                                   f"Step 4 visual evaluation {run_id}")
        results = [judge.evaluate(plans[case_id], case_id) for case_id in case_ids]
    if args.report:
        write_report(results, args.report, args.requests, visual_findings)
    print(json.dumps({"counts": dict(Counter(r["verdict"] for r in results)),
                      "visual_verdicts": vision_counts,
                      "vision_run_dir": str(run_dir) if run_dir else None,
                      "results": results if args.case else None,
                      "report": str(args.report) if args.report else None}, ensure_ascii=False))


if __name__ == "__main__":
    main()
