"""Aggregate actual runtime model usage events for the final run report."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path


def aggregate(events: list[dict], requests: int) -> dict:
    if requests <= 0:
        raise ValueError("request count must be positive")
    models = defaultdict(lambda: {"calls": 0, "input_tokens": 0,
                                  "output_tokens": 0, "cost_usd": Decimal(0)})
    for event in events:
        key = (event.get("component", "evaluator" if event.get("stage", "").endswith("_verification")
                    else "unspecified"), event["provider"], event["model"])
        row = models[key]
        incoming, outgoing = int(event["input_tokens"]), int(event["output_tokens"])
        cost = Decimal(str(event["cost_usd"]))
        if incoming < 0 or outgoing < 0 or cost < 0:
            raise ValueError("negative usage event")
        row["calls"] += 1
        row["input_tokens"] += incoming
        row["output_tokens"] += outgoing
        row["cost_usd"] += cost
    totals = {name: sum(row[name] for row in models.values())
              for name in ("calls", "input_tokens", "output_tokens", "cost_usd")}
    totals["tokens"] = totals["input_tokens"] + totals["output_tokens"]
    totals["average_tokens_per_request"] = Decimal(totals["tokens"]) / requests
    totals["average_cost_usd_per_request"] = totals["cost_usd"] / requests
    return {"requests": requests, "models": dict(models), "totals": totals}


def write_report(summary: dict, path: Path, label: str) -> None:
    totals = summary["totals"]
    lines = ["# Runtime token and cost report", "", f"Run: {label}",
             f"Requests: {summary['requests']}", "",
             "| Component | Provider | Model | Calls | Input tokens | Output tokens | Estimated cost (USD) |",
             "| --- | --- | --- | ---: | ---: | ---: | ---: |"]
    models = summary["models"]
    for component in ("agent", "evaluator"):
        if not any(key[0] == component for key in models):
            lines.append(f"| {component} | None | None | 0 | 0 | 0 | 0.000000 |")
    for (component, provider, model), usage in sorted(models.items()):
        lines.append(f"| {component} | {provider} | {model} | {usage['calls']} | {usage['input_tokens']} | "
                     f"{usage['output_tokens']} | {usage['cost_usd']:.6f} |")
    lines += ["", f"Total model calls: {totals['calls']}",
              f"Total input tokens: {totals['input_tokens']}",
              f"Total output tokens: {totals['output_tokens']}",
              f"Total tokens: {totals['tokens']}",
              f"Average tokens per request: {totals['average_tokens_per_request']:.2f}",
              f"Estimated total cost (USD): {totals['cost_usd']:.6f}",
              f"Estimated cost per request (USD): {totals['average_cost_usd_per_request']:.6f}",
              "", "Counts include runtime model calls only. Manual development-time media review is outside the agent run."]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a runtime model usage report")
    parser.add_argument("--events", type=Path, help="JSONL runtime model-call events")
    parser.add_argument("--requests", type=int, required=True)
    parser.add_argument("--label", default="development evaluation")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    events = []
    if args.events:
        with args.events.open(encoding="utf-8") as stream:
            events = [json.loads(line) for line in stream if line.strip()]
    summary = aggregate(events, args.requests)
    write_report(summary, args.output, args.label)
    print(json.dumps({"model_calls": summary["totals"]["calls"],
                      "total_tokens": summary["totals"]["tokens"],
                      "estimated_cost_usd": float(summary["totals"]["cost_usd"]) }))


if __name__ == "__main__":
    main()
