`# Campaign allocation agent

## Step 1: evidence retrieval

`evidence.py` is the read-only data layer. It validates the request header and
required fields, finds a campaign brief, loads all scopes for a case (including
ineligible scopes needed to explain a rejection), and joins delivery, catalog,
outcome, secondary, ad-limit, comparison, and video-segment records by their IDs.
Each returned record retains its source ID. Reports are selected as the latest
snapshot published by `as_of` for each delivery and measurement. A published
unsettled snapshot stays `pending`; later snapshots are invisible. Delivery
dates, A/B results, video segments, and limit publication/effective dates also
respect `as_of`. It does not calculate metrics or recommend spending.

The API for later layers is:

```python
from evidence import EvidenceRepository

with EvidenceRepository() as repository:
    case = repository.get_case("case_36")
    audit = repository.audit()
```

Inspect the sample or scored evidence and run the audit from the repo root:

```text
python code/evidence.py --requests sample_marketing_requests.csv --case case_01
python code/evidence.py --case case_36
python code/evidence.py --audit
python -m unittest discover -s code -p "test_*.py" -v
```

The audit reports orphan joins and impossible basic counts. It reports defects
instead of silently dropping affected rows.

## Step 2: metrics and allocation

`decision.py` builds one candidate per ad and scope from matched, confirmed
delivery cohorts. It recomputes cost per qualifying outcome, confirmed outcome
count, or net value according to the request, and calculates the secondary rate
from its underlying counts. Pending and unavailable reports cannot fund a
candidate. A Wilson interval describes uncertainty in a confirmed secondary
rate; it is not an additional funding threshold. The signed secondary operator
and limit determine the pass or fail.

The allocator ranks supported pairs by outcome yield per historical dollar, or
by net contribution per dollar for a net-value request. It applies the shared
scope cap, ad spend cap, capacity limit, and budget in cents. Explicit
full-budget alternatives are projected at their signed reservation prices and
at most one positive-net-value booking is selected. Request-specific minimum
confirmed-outcome thresholds are enforced. Remaining money stays unallocated.

`check_guardrails` recomputes candidates from the evidence pack and checks G1
cutoff, G2 eligibility, G3 caps, G4 budget, and G5 secondary compliance.
Inspect a decision with:

```text
python code/main.py --requests sample_marketing_requests.csv --case case_01
python code/main.py --case case_36
```

## Step 3: comparisons, creative, and complete plans

`comparison.py` analyzes both arms of completed comparisons using their linked
delivery and confirmed outcome records. It identifies a single creative element
only when the design isolates it. `test_design.py` proposes a one-element A/B
test when the request calls for one, including the held-fixed settings, a
decision rule, both-arm cost, available rollout balance, and result timing.

`creative.py` checks exact catalog copy, inspected image observations, MP4
duration, and served video windows. The inspected visual details are recorded in
`media_observations.json`; a video observation is tied to a frame inside the
cited segment. `approval.py` screens creative and production constraints before
allocation. `reasoning.py` combines these layers into an output-shaped plan and
checks G6 evidence traceability, G7 comparison attribution, G8 test feasibility,
and G9 creative citations, alongside the Step 2 guardrails.

Inspect a complete sample or scored plan from the repo root:

```text
python code/main.py --full --requests sample_marketing_requests.csv --case case_01
python code/main.py --full --case case_36
python -m unittest discover -s code -p "test_*.py" -q
```

For programmatic use, call `complete_plan(pack, repository.dataset)` after
`EvidenceRepository.get_case(case_id)`. The returned object contains the seven
published output fields and `case_id`, plus internal `guardrails`,
`decision_core`, and `needs_visual_review`. The next step is the CSV writer.
The writer must serialize only published fields, follow
`dataset/output_json.md`, and rerun the agent to create root `output.csv`.

## Step 4: independent evaluator

`evaluation/evaluate.py` opens the request CSV and source SQLite files in
read-only mode. It does not consume the agent's evidence pack or guardrail
results. It independently checks cited IDs and cutoff dates, recomputes primary
and secondary metrics, checks allocations against raw eligibility, caps, limits,
and budget, verifies completed comparison arms and claims of isolated changes,
and checks proposed-test arithmetic and timing. It also validates the published
CSV header, JSON cell shapes, and case coverage. Results are PASS, WARN, or FAIL
with failed checks and trace-step names.

Run sample calibration and the scored development evaluation from the repo root:

```text
python code/evaluation/main.py --requests sample_marketing_requests.csv --report code/evaluation/sample_calibration.md
python code/evaluation/main.py --requests sample_marketing_requests.csv --output dataset/sample_output.csv --report code/evaluation/worked_sample_calibration.md
python code/evaluation/main.py --report code/evaluation/evaluation.md
python -m unittest discover -s code -p "test_*.py" -q
```

After Step 5 generates root `output.csv`, evaluate those actual CSV rows with:

```text
python code/evaluation/main.py --output output.csv --report code/evaluation/evaluation.md
python code/evaluation/usage.py --requests 500 --label "final full run" --output code/evaluation/usage_report.md
```

Pass `--events <runtime-model-calls.jsonl>` to `usage.py` when the runtime uses
models. Each JSONL event needs `provider`, `model`, `input_tokens`,
`output_tokens`, and `cost_usd`. The current deterministic runtime makes zero
model calls; manual creative inspection during development is outside runtime
usage. The evaluator flags visual descriptions for separate human review because
media existence and an agent-authored observation are not independent visual
verification. The final report must be regenerated from the Step 5 run.
