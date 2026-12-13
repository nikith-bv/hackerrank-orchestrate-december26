"""Runtime entry point for Step 2 decisions and Step 3 complete plans."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from decision import allocate
from evidence import DATASET, EvidenceRepository
from reasoning import complete_plan


def plan_case(case_id: str, dataset: Path = DATASET,
              requests_file: str = "marketing_requests.csv") -> dict:
    with EvidenceRepository(dataset, requests_file) as repository:
        return allocate(repository.get_case(case_id))


def full_plan_case(case_id: str, dataset: Path = DATASET,
                   requests_file: str = "marketing_requests.csv") -> dict:
    """Return the Step 3 plan object; retain internal core for later evaluator use."""
    with EvidenceRepository(dataset, requests_file) as repository:
        return complete_plan(repository.get_case(case_id), repository.dataset)


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect deterministic campaign decision")
    parser.add_argument("--case", required=True)
    parser.add_argument("--requests", default="marketing_requests.csv")
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--full", action="store_true", help="include Step 3 comparisons and creative reasoning")
    args = parser.parse_args()
    function = full_plan_case if args.full else plan_case
    print(json.dumps(function(args.case, args.dataset, args.requests),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
