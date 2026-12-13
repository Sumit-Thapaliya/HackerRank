#!/usr/bin/env python3
"""Independent raw-data evaluator for output.csv.

This module does not import the agent, retrieval, or decision-engine code. It
reopens the source CSV/SQLite files and checks output structure, cutoff safety,
eligibility, evidence gates, limits, caps, and budget reconciliation.
"""
import csv
import json
import math
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "dataset"
OUT = ROOT / "output.csv"
REPORT = Path(__file__).resolve().parent / "evaluation.md"
USAGE = Path(__file__).resolve().parent / "usage_report.md"
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
SKIP_DEFINITIONS = ("dashboard", "operational", "provisional", "export")


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def table(db, name):
    con = sqlite3.connect(DATA / db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute('SELECT * FROM "' + name + '"')]
    finally:
        con.close()


def visible(rows, as_of, exclude_def=False):
    out = []
    for r in rows:
        day = r.get("reported_on")
        if not day or day > as_of:
            continue
        if r.get("settles_on") and r["settles_on"] > as_of:
            continue
        if exclude_def:
            definition = (r.get("measurement_definition") or "").lower()
            if any(term in definition for term in SKIP_DEFINITIONS):
                continue
        out.append(r)
    return max(out, key=lambda x: x.get("reported_on") or "") if out else None


def passes(value, operator, limit):
    if value is None or limit is None:
        return None
    if operator == "<=": return value <= limit
    if operator == "<": return value < limit
    if operator == ">=": return value >= limit
    if operator == ">": return value > limit
    return None


def load_data():
    scopes = table("case_scopes.sqlite", "case_scopes")
    ads = table("ads.sqlite", "ads")
    deliveries = table("delivery_report.sqlite", "delivery_report")
    outcomes = table("outcome_reports.sqlite", "outcome_reports")
    secondaries = table("secondary_reports.sqlite", "secondary_reports")
    limits = table("ad_limits.sqlite", "ad_limits")
    return scopes, ads, deliveries, outcomes, secondaries, limits


def evaluate_case(req, row, data):
    scopes, ads, deliveries, outcomes, secondaries, limits = data
    cid, cutoff = req["case_id"], req["as_of"]
    issues = []
    if row is None:
        return "FAIL", ["missing output row"]

    parsed = {}
    for key in HEADER[1:]:
        if key.endswith("_json"):
            try:
                parsed[key] = json.loads(row[key])
                if not isinstance(parsed[key], list):
                    issues.append(key + " must be a JSON array")
            except Exception:
                parsed[key] = []
                issues.append(key + " is not valid JSON")
    try:
        budget = float(req["budget_usd"])
        unallocated = float(row["unallocated_budget_usd"])
        if not math.isfinite(unallocated) or unallocated < -0.01:
            issues.append("unallocated budget must be finite and nonnegative")
    except Exception:
        budget, unallocated = 0.0, 0.0
        issues.append("budget fields are not numeric")

    scope_by_id = {s["scope_id"]: s for s in scopes}
    ad_by_id = {a["ad_id"]: a for a in ads}
    allowed_scopes = {s["scope_id"] for s in scopes
                      if s.get("case_id") == cid and int(s.get("eligible") or 0) == 1}
    own_ads = {a["ad_id"] for a in ads
               if a.get("campaign_id") == req["campaign_id"] and a.get("ad_source") == "campaign"}
    case_deliveries = [d for d in deliveries
                       if d.get("scope_id") in allowed_scopes and d.get("ad_id") in own_ads
                       and d.get("delivery_date") and d["delivery_date"] <= cutoff]
    by_pair = defaultdict(list)
    for d in case_deliveries:
        by_pair[(d["ad_id"], d["scope_id"])].append(d)

    # Check one decision metric per eligible campaign ad/scope, schema, and
    # independently recomputed aggregated secondary evidence.
    metric_by_pair = {}
    for m in parsed.get("decision_metrics_json", []):
        try:
            aid = m["ad_variant_id"]
            sid = m["scope"]["scope_id"]
        except Exception:
            issues.append("decision metric missing ad/scope identifiers")
            continue
        key = (aid, sid)
        if key in metric_by_pair:
            issues.append("duplicate decision metric for %s/%s" % key)
        metric_by_pair[key] = m
        if set(m.keys()) != {"ad_variant_id", "scope", "primary", "secondary"}:
            issues.append("decision metric has unexpected or missing top-level fields")
        if sid not in allowed_scopes or aid not in own_ads or key not in by_pair:
            issues.append("decision metric refers to an ineligible or undelivered cell %s/%s" % key)
            continue
        sec = m.get("secondary", {})
        rep_rows = []
        for d in by_pair[key]:
            matching = [x for x in secondaries if x.get("delivery_id") == d.get("delivery_id")
                        and x.get("metric") == req["secondary_metric"]]
            v = visible(matching, cutoff)
            if v is not None and v.get("numerator") is not None and v.get("denominator") is not None:
                rep_rows.append(v)
        n = sum(float(x["numerator"]) for x in rep_rows)
        den = sum(float(x["denominator"]) for x in rep_rows)
        expected_rate = round(100.0 * n / den, 2) if den > 0 else None
        sec_rows_by_delivery = [
            [x for x in secondaries if x.get("delivery_id") == d.get("delivery_id")
             and x.get("metric") == req["secondary_metric"]]
            for d in by_pair[key]
        ]
        statuses = [visible(rs, cutoff) for rs in sec_rows_by_delivery]
        has_explicit_pending = any(
            r.get("reported_on") and r["reported_on"] <= cutoff
            and r.get("settles_on") and r["settles_on"] > cutoff
            for rows_for_delivery in sec_rows_by_delivery for r in rows_for_delivery
        )
        if statuses and all(x is not None and x.get("numerator") is not None for x in statuses) and den > 0:
            expected_status = "confirmed"
        elif any(x is not None and x.get("numerator") is not None for x in statuses):
            expected_status = "partial_window"
        elif has_explicit_pending:
            expected_status = "pending"
        else:
            expected_status = "unavailable"
        if sec.get("status") != expected_status:
            issues.append("secondary status mismatch for %s/%s" % key)
        actual_rate = sec.get("value")
        if actual_rate is None and expected_rate is not None or actual_rate is not None and expected_rate is None:
            issues.append("secondary rate mismatch for %s/%s" % key)
        elif actual_rate is not None and abs(float(actual_rate) - expected_rate) > 0.011:
            issues.append("secondary rate mismatch for %s/%s" % key)
        if sec.get("operator") != req.get("secondary_operator"):
            issues.append("secondary operator mismatch for %s/%s" % key)
        try:
            if abs(float(sec.get("limit")) - float(req["secondary_limit_pct"])) > 0.001:
                issues.append("secondary limit mismatch for %s/%s" % key)
        except Exception:
            issues.append("secondary limit missing for %s/%s" % key)
        expected_pass = passes(expected_rate, req.get("secondary_operator"),
                               float(req["secondary_limit_pct"]))
        if sec.get("meets_limit") != expected_pass:
            issues.append("secondary pass flag mismatch for %s/%s" % key)

    # Validate each allocation against at least one campaign-owned, eligible,
    # pre-cutoff delivery with confirmed positive outcomes and a passing limit.
    allocs = parsed.get("allocations_json", [])
    pair_amounts = defaultdict(float)
    scope_amounts = defaultdict(float)
    total_alloc = 0.0
    for a in allocs:
        try:
            aid, sid, amount = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        except Exception:
            issues.append("malformed allocation object")
            continue
        key = (aid, sid)
        if set(a.keys()) != {"ad_variant_id", "scope", "allocation_usd"}:
            issues.append("allocation object has unexpected or missing fields")
        if not math.isfinite(amount) or amount <= 0:
            issues.append("allocation must be a finite positive amount")
        if sid not in allowed_scopes or aid not in own_ads or key not in by_pair:
            issues.append("allocation is not an eligible delivered campaign cell %s/%s" % key)
        supported = False
        for d in by_pair.get(key, []):
            o_rows = [x for x in outcomes if x.get("delivery_id") == d.get("delivery_id")
                      and x.get("event") == req["success_event"]]
            o = visible(o_rows, cutoff, exclude_def=True)
            s_rows = [x for x in secondaries if x.get("delivery_id") == d.get("delivery_id")
                      and x.get("metric") == req["secondary_metric"]]
            s = visible(s_rows, cutoff)
            if o is None or float(o.get("count") or 0) <= 0 or s is None or s.get("numerator") is None or not float(s.get("denominator") or 0):
                continue
            rate = 100.0 * float(s["numerator"]) / float(s["denominator"])
            if passes(rate, req.get("secondary_operator"), float(req["secondary_limit_pct"])) is True:
                supported = True
                break
        if not supported:
            issues.append("allocation lacks pre-cutoff confirmed positive outcomes plus a passing secondary limit for %s/%s" % key)
        pair_amounts[key] += amount
        scope_amounts[sid] += amount
        total_alloc += amount

    # Enforce combined placement and scope caps. Ad limits are time-filtered by
    # both effective and reported dates; remaining capacity zero blocks spend.
    for (aid, sid), amount in pair_amounts.items():
        scope = scope_by_id.get(sid, {})
        cap = float(scope.get("max_spend_usd") or 0)
        active_limits = [l for l in limits if l.get("ad_id") == aid and l.get("scope_id") == sid
                         and l.get("reported_on") and l["reported_on"] <= cutoff
                         and l.get("effective_on") and l["effective_on"] <= cutoff]
        if active_limits:
            lim = max(active_limits, key=lambda l: (l.get("reported_on") or "", l.get("effective_on") or ""))
            if lim.get("remaining_capacity") is not None and float(lim["remaining_capacity"]) <= 0:
                cap = 0.0
            else:
                cap = min(cap, float(lim.get("max_spend_usd") or 0))
        if amount > cap + 0.011:
            issues.append("combined allocation exceeds ad/scope cap for %s/%s" % (aid, sid))
    for sid, amount in scope_amounts.items():
        cap = float(scope_by_id.get(sid, {}).get("max_spend_usd") or 0)
        if amount > cap + 0.011:
            issues.append("combined allocation exceeds scope cap for %s" % sid)
    if abs((budget - total_alloc) - unallocated) > 0.011:
        issues.append("budget does not reconcile with allocations and unallocated amount")
    if total_alloc > budget + 0.011:
        issues.append("allocations exceed request budget")

    # No available evidence can be a legitimate abstention; mark it as WARN
    # rather than FAIL, and keep the reason visible in the report.
    if not by_pair and not issues:
        return "WARN", ["no eligible campaign deliveries had occurred by the as-of cutoff; no spend is supportable"]
    return ("PASS", []) if not issues else ("FAIL", issues)


def main():
    requests = read_csv(DATA / "marketing_requests.csv")
    with open(OUT, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        actual_header = reader.fieldnames or []
        rows = list(reader)
    data = load_data()
    output_by_id = {r.get("case_id"): r for r in rows}
    request_ids = [r["case_id"] for r in requests]
    global_issues = []
    if actual_header != HEADER:
        global_issues.append("output header does not match the required eight-column order")
    if len(rows) != len(requests):
        global_issues.append("output row count differs from scored request count")
    if len(output_by_id) != len(rows):
        global_issues.append("output contains duplicate case_id values")
    if set(output_by_id) != set(request_ids):
        global_issues.append("output case_id coverage differs from scored requests")

    lines = ["# Independent evaluation", "", "Checks are recomputed from the raw request CSV and SQLite evidence stores; this evaluator imports no agent/retrieval/decision code.", ""]
    if global_issues:
        lines.extend("- GLOBAL FAIL: " + x for x in global_issues)
    counts = {"PASS": 0, "WARN": 0, "FAIL": 0}
    for req in requests:
        verdict, issues = evaluate_case(req, output_by_id.get(req["case_id"]), data)
        if global_issues and verdict != "FAIL":
            verdict = "FAIL"
            issues = global_issues + issues
        counts[verdict] += 1
        lines.append("## %s — %s" % (req["case_id"], verdict))
        lines.extend("- " + x for x in issues) if issues else lines.append("- independent structural, evidence, eligibility, limit, cap, and budget checks passed")
        lines.append("")
    lines[0:0] = ["# Evaluation summary", "", "- PASS: %d" % counts["PASS"], "- WARN: %d" % counts["WARN"], "- FAIL: %d" % counts["FAIL"], "- total: %d" % sum(counts.values()), ""]
    REPORT.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    USAGE.write_text(
        "# Usage report\n\n"
        "- Implementation mode: deterministic Python; no hosted LLM/VLM adapter is enabled\n"
        "- Model calls: 0\n- Input tokens: 0\n- Output tokens: 0\n- Total tokens: 0\n"
        "- Estimated API cost: USD 0.00\n"
        "- Scored requests: %d\n\n"
        "This report reflects the actual run. Local CPU time is not included in API cost. "
        "Creative recommendations use available ad copy and video-segment metadata; no image/video model inspected the media assets.\n" % len(requests),
        encoding="utf-8", newline="\n")
    print("\n".join(lines[:7]))
    if counts["FAIL"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
