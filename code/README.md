# Campaign allocation agent

## Reproduce

From the repository root (the directory containing `dataset/`), with Python 3.10+:

```bash
python3 code/main.py
python3 code/evaluation/evaluate.py
```

Run the 37 published sample cases against `dataset/sample_output.csv` before a full run:

```bash
python3 code/main.py --sample
```

The solution uses only the Python standard library. The final run reads the request CSV and SQLite evidence stores and writes `output.csv` at the repository root. It recomputes decisions by default; `--cache` is an opt-in local speed-up and should not be used for the final submission run.

## Decision method and safeguards

- Treat each request's `as_of` as a hard cutoff for delivery dates, report dates, ad-limit effective dates, and A/B evidence.
- A report published by the cutoff with a NULL `settles_on` is usable; a report with an explicit settlement date after the cutoff is pending and excluded from funding evidence.
- Restrict funding to campaign-owned ads and eligible scopes. Peer ads are excluded from spend recommendations.
- Require positive confirmed qualifying outcomes and a confirmed secondary metric that passes the request's operator/limit. Pending, unavailable, partial, or failing secondary evidence is not a pass.
- Rank eligible placements against the stated objective and cap spend by the request budget, scope maximum, and active ad limit. Keep unsupported money unallocated.
- Keep rollout allocations separate from estimated A/B test costs. A/B and creative recommendations are evidence-linked; video metadata is a test cue, not proof of incremental lift.
- Serialize compact JSON arrays and emit UTF-8 CSV with LF line endings.

## Validation and limitations

`--sample` compares allocations and unallocated budget with all 37 published worked examples. `evaluation/evaluate.py` is a separate checker: it imports no agent, retrieval, or engine module; it reloads the raw request CSV and SQLite databases to check output schema, case coverage, evidence cutoff, eligibility, funding support, secondary limits, caps, and budget reconciliation. Its `evaluation.md` gives one verdict per scored request; `usage_report.md` reflects the actual run.

This submitted implementation is deterministic Python, not an LLM/VLM-powered runtime. It makes zero hosted model calls and does not inspect the actual media pixels; creative guidance uses available ad copy and video-segment metadata. Do not claim otherwise. The independent evaluator reports unsupported/no-evidence cases as WARN rather than treating a safe abstention as a formatting failure.
