# Campaign allocation agent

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
scope cap, ad spend cap, capacity limit, and budget in cents. A signed ad ceiling
can authorize spend in a scope with an unset ceiling. A recorded $0 scope cap
prevents spending. A placement with neither ceiling requires spend approval. Explicit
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
`media_observations.json` and come from manual review of the supplied assets.
A video observation is tied to a frame inside the cited segment. The allocation
agent makes no model calls. `approval.py` screens creative and production
constraints using the supplied assets and signed requirements before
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
`decision_core`, and `needs_visual_review`.

## Step 4: independent evaluator

`evaluation/evaluate.py` opens the request CSV and source SQLite files in
read-only mode. It does not consume the agent's evidence pack or guardrail
results. It independently checks cited IDs and cutoff dates, recomputes primary
and secondary metrics, checks allocations against raw eligibility, caps, limits,
and budget, verifies completed comparison arms and claims of isolated changes,
and reconstructs signed test pricing, availability, and delivery plus review
timing from source records. It checks the request's readout date and flags
unexplained idle budget when a supported ad has spend headroom. It also validates the published
CSV header, JSON cell shapes, and case coverage. Results are PASS, WARN, or FAIL
with failed checks and trace-step names.

Run sample calibration and the scored development evaluation from the repo root:

```text
python code/evaluation/main.py --requests sample_marketing_requests.csv --report code/evaluation/sample_calibration.md
python code/evaluation/main.py --requests sample_marketing_requests.csv --output dataset/sample_output.csv --report code/evaluation/worked_sample_calibration.md
python code/evaluation/main.py --report code/evaluation/evaluation.md
python -m unittest discover -s code -p "test_*.py" -q
```

To evaluate an existing root `output.csv` separately, run:

```text
python code/evaluation/main.py --output output.csv --report code/evaluation/evaluation.md
python code/evaluation/usage.py --requests 500 --label "final full run" --output code/evaluation/usage_report.md
```

Pass `--events <runtime-model-calls.jsonl>` to `usage.py` when the runtime uses
models. Each JSONL event needs `provider`, `model`, `input_tokens`,
`output_tokens`, and `cost_usd`. The `component` field identifies the agent or
evaluator. The report shows zero planning calls and attributes live vision
calls to the evaluator. Without API verification, visual claims receive WARN.

To independently verify those claims in Step 4, install `requirements.txt`,
set `OPENAI_API_KEY` in the environment, and run:

```text
python code/evaluation/main.py --vision-api --report code/evaluation/evaluation.md
```

The evaluator extracts claims from the Step 3 plans, reopens each raw image or
served video window, and classifies the claim as `verified`, `contradicted`, or
`uncertain`. Verified claims can PASS; contradictions FAIL; unresolved claims
remain WARN. The API cache is keyed by asset hash and claim. Claim records,
model-call events, and visual verdicts go under `media-review/evaluator-runs/`;
`evaluation/usage_report.md` records tokens and estimated cost for that
evaluator run. Step 3 generates rationales for completed comparisons only when
an analyzed comparison exists; proposed tests remain in `comparisons_json`.
When a model name in a visual claim is present in the linked raw ad copy, Step 4
records that catalog source separately and asks the media API to verify the
remaining visible detail. The catalog never substitutes for proof of a scene,
screen, or on-screen label.

## Step 5: scored run and submission gate

From the repository root, install the dependency, set `OPENAI_API_KEY` in the
environment, and run one command to generate all 500 plans through
`complete_plan`, write root `output.csv`, and independently evaluate that exact
file with Step 4's visual API:

```text
python -m pip install -r code/requirements.txt
python code/run.py
```

The command validates the published CSV header, JSON fields, and case coverage.
It writes a unique run directory under `media-review/full-runs/` with a manifest,
visual claims and verdicts, model-call events, and one scored trace per case.
`code/evaluation/evaluation.md` contains the per-case verdicts, while
`code/evaluation/usage_report.md` reports the calls, tokens, and estimated cost
of this same run. Both reports include the CSV SHA-256. An empty CSV field or
missing case fails validation; a FAIL, WARN, or known malformed rationale
stops the release gate after preserving diagnostic artifacts. Do not edit CSV
rows to clear a blocker.

After a clean run, use its printed run directory to stage and verify `code.zip`:

```text
python code/package.py --run-dir media-review/full-runs/RUN_ID
```

The packager checks the output hash, report linkage, and 500 trace IDs, and
excludes datasets, caches, and credentials. Once the coding session is closed,
export its completed trace under `agent-trace/codex/` as described in
`agent_trace_instructions.md`; then use `--agent-trace-dir agent-trace` to build
`agent-trace.zip` and `chat_transcript.zip`.

For an offline development check, `python code/run.py --vision-results
PATH_TO_VISUAL_VERDICTS` reuses a matching verdict file and records zero model
calls for that replay. Replay mode cannot pass the submission packaging gate.
The live visual API may return a different classification on a later run and
incurs the model costs reported from its actual calls.
