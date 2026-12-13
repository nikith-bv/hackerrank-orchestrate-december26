"""Produce the scored CSV and independently evaluate the exact generated file."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from evidence import DATASET, EvidenceRepository
from reasoning import complete_plan
from evaluation.evaluate import RawEvaluator, validate_output_csv
from evaluation.main import read_plans, write_report
from evaluation.usage import aggregate, write_report as write_usage_report
from evaluation.visual_verify import claims_for_plan, verify

OUTPUT_FIELDS = ("case_id", "allocations_json", "unallocated_budget_usd",
                 "decision_metrics_json", "creative_recommendations_json",
                 "comparisons_json", "evidence_refs_json", "rationale")
JSON_FIELDS = tuple(field for field in OUTPUT_FIELDS if field.endswith("_json"))


def write_output(plans: list[dict], path: Path) -> str:
    """Serialize API plans once, without any per-row corrections or postprocessing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".pending")
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=OUTPUT_FIELDS, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            row = {field: plan[field] for field in OUTPUT_FIELDS}
            for field in JSON_FIELDS:
                row[field] = json.dumps(row[field], ensure_ascii=False, separators=(",", ":"))
            writer.writerow(row)
    os.replace(temporary, path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_commit() -> str | None:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=DATASET.parent,
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def run(dataset: Path, output: Path, run_dir: Path, evaluation_report: Path,
        usage_report: Path, vision_results: Path | None = None) -> dict:
    if run_dir.exists() and any(run_dir.iterdir()):
        raise ValueError(f"Run directory already has files: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)
    plans = []
    with EvidenceRepository(dataset) as repository:
        case_ids = list(repository.requests)
        for case_id in case_ids:
            plans.append(complete_plan(repository.get_case(case_id), repository.dataset))
    digest = write_output(plans, output)
    problems = validate_output_csv(output, set(case_ids))
    if problems:
        raise ValueError(f"Generated CSV failed output contract: {problems[:10]}")

    csv_plans = read_plans(output)
    with RawEvaluator(dataset) as judge:
        claims = [claim for case_id in case_ids
                  for claim in claims_for_plan(csv_plans[case_id], judge._case(case_id), judge.dataset)]
        claim_path = run_dir / "claims.jsonl"
        with claim_path.open("w", encoding="utf-8", newline="\n") as stream:
            for claim in claims:
                stream.write(json.dumps(claim, ensure_ascii=False, separators=(",", ":")) + "\n")
        if vision_results:
            verified = [json.loads(line) for line in vision_results.read_text(encoding="utf-8").splitlines()
                        if line.strip()]
            if {row["claim_id"] for row in verified} != {claim["claim_id"] for claim in claims}:
                raise ValueError("Reused vision results do not match generated CSV claims")
        else:
            verified = verify(claims, dataset, run_dir / "vision-cache", run_dir / "model_calls.jsonl")
        with (run_dir / "visual_verdicts.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
            for row in verified:
                stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        judge.visual_results = {row["claim_id"]: row for row in verified}
        results = [judge.evaluate(csv_plans[case_id], case_id) for case_id in case_ids]

    by_claim = defaultdict(list)
    for claim in claims:
        by_claim[claim["claim_id"]].append(claim)
    unresolved = {row["claim_id"]: row for row in verified if row["verdict"] != "verified"}
    visual_findings = [{**claim, **row} for claim_id, row in unresolved.items()
                       for claim in by_claim[claim_id]]
    write_report(results, evaluation_report, "scored output.csv", visual_findings)
    with evaluation_report.open("a", encoding="utf-8", newline="\n") as stream:
        attributed = [claim for claim in claims if claim["catalog_attribution"]]
        if attributed:
            stream.write("\n## Catalog-backed visual claims\n\n")
            stream.write("| Case ID | Catalog source | Model | Pixel hypothesis | API verdict |\n")
            stream.write("| --- | --- | --- | --- | --- |\n")
            verified_by_id = {row["claim_id"]: row for row in verified}
            for claim in attributed:
                for item in claim["catalog_attribution"]:
                    cells = (claim["case_id"], item["source_id"], item["model"],
                             claim["visual_hypothesis"],
                             verified_by_id[claim["claim_id"]]["verdict"])
                    stream.write("| " + " | ".join(str(value).replace("|", "\\|")
                                                   for value in cells) + " |\n")
        stream.write(f"\nOutput SHA-256: {digest}\n")
    event_path = run_dir / "model_calls.jsonl"
    events = ([json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
              if event_path.is_file() else [])
    usage = aggregate(events, len(case_ids))
    write_usage_report(usage, usage_report,
                       f"{run_dir.name}; output SHA-256 {digest}")
    trace_dir = run_dir / "scored-traces"
    trace_dir.mkdir()
    claims_by_case = defaultdict(list)
    verified_by_id = {row["claim_id"]: row for row in verified}
    for claim in claims:
        claims_by_case[claim["case_id"]].append({**claim,
            "independent_verification": verified_by_id[claim["claim_id"]]})
    for plan, verdict in zip(plans, results):
        trace = {"run_id": run_dir.name, "case_id": plan["case_id"],
                 "evidence_source_ids": [ref["source_id"] for ref in plan["evidence_refs_json"]],
                 "decision_metrics": plan["decision_metrics_json"],
                 "allocations": plan["allocations_json"],
                 "comparisons": plan["comparisons_json"],
                 "creative_recommendations": plan["creative_recommendations_json"],
                 "agent_guardrails": plan["guardrails"],
                 "visual_claims": claims_by_case[plan["case_id"]],
                 "evaluator": verdict}
        (trace_dir / f"{plan['case_id']}.json").write_text(
            json.dumps(trace, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8", newline="\n")
    counts = dict(Counter(result["verdict"] for result in results))
    bad_rationale = sum("Completed comparison None" in plan["rationale"] for plan in csv_plans.values())
    manifest = {"run_id": run_dir.name, "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "git_commit": _git_commit(), "requests": len(case_ids),
                "output_sha256": digest, "output_csv": str(output),
                "visual_claims": len(claims), "visual_verdicts": dict(Counter(v["verdict"] for v in verified)),
                "evaluator_verdicts": counts, "incorrect_comparison_rationales": bad_rationale,
                "model_calls": usage["totals"]["calls"],
                "input_tokens": usage["totals"]["input_tokens"],
                "output_tokens": usage["totals"]["output_tokens"],
                "estimated_cost_usd": str(usage["totals"]["cost_usd"]),
                "model_ids": sorted({event["model"] for event in events}),
                "vision_mode": "replay" if vision_results else "api",
                "vision_results_source": str(vision_results) if vision_results else None,
                "vision_prompt_version": "evaluation.visual_verify.v1"}
    (run_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8", newline="\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate and evaluate the complete scored CSV")
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--output", type=Path, default=DATASET.parent / "output.csv")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--evaluation-report", type=Path,
                        default=Path(__file__).resolve().parent / "evaluation" / "evaluation.md")
    parser.add_argument("--usage-report", type=Path,
                        default=Path(__file__).resolve().parent / "evaluation" / "usage_report.md")
    parser.add_argument("--vision-results", type=Path,
                        help="replay prior API verdicts for an offline development run")
    args = parser.parse_args()
    run_id = datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S%fZ")
    run_dir = args.run_dir or DATASET.parent / "media-review" / "full-runs" / run_id
    manifest = run(args.dataset, args.output, run_dir, args.evaluation_report,
                   args.usage_report, args.vision_results)
    print(json.dumps(manifest, ensure_ascii=False))
    if manifest["evaluator_verdicts"].get("FAIL") or manifest["evaluator_verdicts"].get("WARN") or manifest["incorrect_comparison_rationales"]:
        raise SystemExit("Run has release blockers; inspect the evaluator report and manifest.")


if __name__ == "__main__":
    main()
