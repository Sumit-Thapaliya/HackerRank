"""Entry point: read marketing requests, run the agent, write output.csv.

Run:
    python3 code/main.py                # full 500-case run -> ../output.csv
    python3 code/main.py --sample       # 37 samples, validated against sample_output.csv
"""
import argparse
import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import retrieval as R
import agent as A

REPO = R.REPO
OUT_CSV = os.path.join(REPO, "output.csv")
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")


def norm_request(row):
    return {
        "case_id": row["case_id"],
        "campaign_id": row["campaign_id"],
        "question": row.get("question", ""),
        "as_of": row["as_of"],
        "decision_deadline": row.get("decision_deadline", ""),
        "budget_usd": float(row["budget_usd"]),
        "objective": row["objective"],
        "success_event": row["success_event"],
        "outcome_value_usd": row.get("outcome_value_usd", ""),
        "incentive_cost_usd": row.get("incentive_cost_usd", ""),
        "secondary_metric": row["secondary_metric"],
        "secondary_operator": row.get("secondary_operator", "<="),
        "secondary_limit_pct": float(row["secondary_limit_pct"]) if row.get("secondary_limit_pct") not in (None, "") else None,
    }


COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def run(requests, use_cache=False):
    # Recompute by default so a changed input or code version cannot silently
    # reuse stale per-case decisions. Cache is opt-in for local experimentation.
    if use_cache:
        os.makedirs(CACHE, exist_ok=True)
    plans = []
    for i, row in enumerate(requests):
        req = norm_request(row)
        cid = req["case_id"]
        cache_path = os.path.join(CACHE, cid + ".json")
        if use_cache and os.path.exists(cache_path):
            with open(cache_path, encoding="utf-8") as f:
                plans.append(json.load(f))
            continue
        plan = A.build_plan(req)
        if use_cache:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(plan, f)
        plans.append(plan)
        if (i + 1) % 50 == 0:
            print("processed %d/%d" % (i + 1, len(requests)), flush=True)
    return plans


def write_csv(plans, path):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(COLUMNS)
        for p in plans:
            w.writerow([p["case_id"], dumps(p["allocations_json"]), p["unallocated_budget_usd"],
                        dumps(p["decision_metrics_json"]), dumps(p["creative_recommendations_json"]),
                        dumps(p["comparisons_json"]), dumps(p["evidence_refs_json"]), p["rationale"]])


def validate_samples():
    import collections

    samples = R.sample_requests()
    plans = run(samples, use_cache=False)
    # load gold
    gold = {}
    with open(os.path.join(R.DATA, "sample_output.csv"), encoding="utf-8") as f:
        for row in csv.DictReader(f):
            gold[row["case_id"]] = row
    exact_alloc = exact_unalloc = 0
    total = len(plans)
    rows = []
    for p in plans:
        g = gold.get(p["case_id"])
        if not g:
            continue
        ga = sorted(json.loads(g["allocations_json"]),
                    key=lambda a: (a["scope"]["scope_id"], a["ad_variant_id"]))
        ma = sorted(p["allocations_json"],
                    key=lambda a: (a["scope"]["scope_id"], a["ad_variant_id"]))
        a_ok = ga == ma
        u_ok = float(g["unallocated_budget_usd"]) == p["unallocated_budget_usd"]
        exact_alloc += a_ok
        exact_unalloc += u_ok
        rows.append((p["case_id"], a_ok, u_ok))
    print("SAMPLE VALIDATION (%d cases)" % total)
    print("  allocations exact match : %d/%d" % (exact_alloc, total))
    print("  unallocated exact match: %d/%d" % (exact_unalloc, total))
    miss = [r for r in rows if not (r[1] and r[2])]
    if miss:
        print("  mismatches:", miss[:10])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true", help="run 37 samples + validate")
    ap.add_argument("--cache", action="store_true", help="reuse local case cache (not recommended for final run)")
    args = ap.parse_args()
    if args.sample:
        validate_samples()
        return
    requests = R.all_requests()
    plans = run(requests, use_cache=args.cache)
    write_csv(plans, OUT_CSV)
    print("wrote %s (%d rows)" % (OUT_CSV, len(plans)))


if __name__ == "__main__":
    main()
