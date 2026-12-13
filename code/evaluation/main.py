"""Run the independent evaluator on generated per-case plans."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))

from evidence import EvidenceRepository  # Agent under evaluation; never used by RawEvaluator.
from reasoning import complete_plan
from evaluate import DATASET, JSON_FIELDS, RawEvaluator, validate_output_csv


def write_report(results: list[dict], path: Path, label: str) -> None:
    counts = Counter(result["verdict"] for result in results)
    lines = [f"# {label} independent evaluation", "",
             f"Cases: {len(results)}. PASS: {counts['PASS']}; WARN: {counts['WARN']}; FAIL: {counts['FAIL']}.", "",
             "A WARN for visual detail means the source media exists but the description still needs an independent human review.", "",
             "| Case ID | Verdict | Failed checks | Warnings | Trace steps |",
             "| --- | --- | --- | --- | --- |"]
    for result in results:
        cells = [result["case_id"], result["verdict"],
                 ", ".join(result["failures"]) or "—",
                 ", ".join(result["warnings"]) or "—",
                 ", ".join(result["trace_steps"]) or "—"]
        lines.append("| " + " | ".join(str(value).replace("|", "\\|") for value in cells) + " |")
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
    args = parser.parse_args()
    with RawEvaluator(args.dataset, args.requests) as judge:
        case_ids = [args.case] if args.case else sorted(judge.requests)
        if args.output:
            problems = validate_output_csv(args.output, set(judge.requests))
            if problems:
                parser.error("output CSV failed schema/coverage: " + ", ".join(problems[:10]))
            plans = read_plans(args.output)
            results = [judge.evaluate(plans[case_id], case_id) for case_id in case_ids]
        else:
            with EvidenceRepository(args.dataset, args.requests) as agent:
                results = [judge.evaluate(complete_plan(agent.get_case(case_id), agent.dataset), case_id)
                           for case_id in case_ids]
    if args.report:
        write_report(results, args.report, args.requests)
    print(json.dumps({"counts": dict(Counter(r["verdict"] for r in results)),
                      "results": results if args.case else None,
                      "report": str(args.report) if args.report else None}, ensure_ascii=False))


if __name__ == "__main__":
    main()
