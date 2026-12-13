"""Deterministic decision engine.

Builds one evidence cell per (ad, scope) delivery, decides fundability from the
request's rules, and allocates the remaining budget. Budget math and limit
checks live here in code (not in the model) because they are safety-critical.
"""
import re
from collections import defaultdict

import retrieval as R


def pct(num, den):
    if num is None or den in (None, 0):
        return None
    return round(100.0 * num / den, 2)


def meets_limit(rate, request):
    if rate is None:
        return None
    op = request.get("secondary_operator", "<=")
    limit = request.get("secondary_limit_pct")
    if limit is None:
        return None
    if op == "<=":
        return rate <= limit
    if op == ">=":
        return rate >= limit
    if op == "<":
        return rate < limit
    if op == ">":
        return rate > limit
    return None


def parse_units(question, outcome_value):
    """Per-unit contribution for net_value objectives."""
    if outcome_value not in (None, "", "None"):
        try:
            return {"_global": float(outcome_value)}
        except (TypeError, ValueError):
            pass
    m = re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s*per qualifying unit for (ad_\d+)", question or "")
    if m:
        return {ad: float(v) for v, ad in m}
    m = re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s*(?:per|/)\s*(?:qualifying\s*)?unit", question or "")
    if m:
        return {"_global": float(m[0])}
    return {}


def pool_cell(delivery, request, as_of):
    ad_id = delivery["ad_id"]
    a = R.ad(ad_id)
    if a is None:
        return None
    cell = {
        "ad_id": ad_id,
        "scope_id": delivery["scope_id"],
        "delivery_id": delivery["delivery_id"],
        "campaign_id": a.get("campaign_id"),
        "ad_source": a.get("ad_source"),
        "media_path": a.get("media_path"),
        "cta": a.get("cta"),
        "ad_copy": a.get("ad_copy"),
        "spend": delivery["spend_usd"],
    }
    # qualifying outcomes
    o = R.outcome_report(delivery["delivery_id"], request["success_event"], as_of)
    if o is None:
        status = "pending" if R.report_pending(delivery["delivery_id"], "event", request["success_event"], as_of) else "unavailable"
        cell.update(outcomes=None, outcome_status=status)
    else:
        cell.update(
            outcomes=o["count"],
            outcome_status="confirmed" if o["reported_on"] <= as_of else "pending",
            outcome_report_id=o["report_id"],
        )
    # secondary metric
    sec = R.secondary_report(delivery["delivery_id"], request["secondary_metric"], as_of)
    if sec is None or sec.get("numerator") is None:
        status = "pending" if R.report_pending(delivery["delivery_id"], "metric", request["secondary_metric"], as_of) else "unavailable"
        cell.update(sec_rate=None, sec_status=status)
    else:
        cell.update(
            sec_rate=pct(sec["numerator"], sec["denominator"]),
            sec_status="confirmed" if sec["reported_on"] <= as_of else "pending",
            sec_num=sec["numerator"],
            sec_den=sec["denominator"],
            sec_report_id=sec["report_id"],
        )
    # cost per outcome
    if cell.get("outcomes") and cell["outcomes"] > 0 and cell["spend"]:
        cell["cost_per_outcome"] = round(cell["spend"] / cell["outcomes"], 2)
    else:
        cell["cost_per_outcome"] = None
    return cell


def build_cells(request):
    as_of = request["as_of"]
    campaign_id = request["campaign_id"]
    objective = request["objective"]
    units = parse_units(request.get("question", ""), request.get("outcome_value_usd"))

    cells = []
    for scope_id in R.eligible_scope_ids(request["case_id"]):
        scope = R.scope(scope_id)
        for d in R.deliveries(scope_id):
            # The delivery itself must have happened by the request cutoff.
            if not d.get("delivery_date") or d["delivery_date"] > as_of:
                continue
            cell = pool_cell(d, request, as_of)
            if cell is None:
                continue
            # only this campaign's own ads are fundable
            if cell["ad_source"] != "campaign" or cell["campaign_id"] != campaign_id:
                continue
            cell["scope_max"] = scope["max_spend_usd"]
            matching_limits = [l for l in R.ad_limits(scope_id, as_of) if l["ad_id"] == cell["ad_id"]]
            lim = max(matching_limits, key=lambda l: (l.get("reported_on") or "", l.get("effective_on") or "")) if matching_limits else None
            cell["ad_limit"] = lim["max_spend_usd"] if lim else None
            cell["ad_limit_id"] = lim["limit_id"] if lim else None
            caps = [scope["max_spend_usd"]]
            if lim:
                caps.append(lim["max_spend_usd"])
            cell["cap"] = min(caps)

            # net value
            per = units.get(cell["ad_id"], units.get("_global"))
            if per is not None and cell.get("outcomes"):
                cell["net_value"] = round(cell["outcomes"] * per - cell["spend"], 2)
            else:
                cell["net_value"] = None

            # fundability
            reasons = []
            if cell.get("outcomes") is None or cell["outcomes"] <= 0:
                reasons.append("no confirmed qualifying outcomes")
            if cell.get("sec_status") != "confirmed":
                reasons.append("secondary evidence %s" % cell.get("sec_status"))
            elif meets_limit(cell["sec_rate"], request) is not True:
                reasons.append("secondary limit is not established as passed")
            cell["fundable"] = len(reasons) == 0
            cell["exclude_reason"] = "; ".join(reasons)
            cells.append(cell)
    return cells


def _priority(cell, objective):
    o = (objective or "").lower()
    if "cost" in o:
        # Lower cost per confirmed outcome is better.
        return (cell.get("cost_per_outcome") is None, cell.get("cost_per_outcome") or 1e9)
    if "value" in o:
        # Compare contribution efficiency per dollar of historical spend.
        # For a shared per-unit contribution, lower cost per outcome yields the
        # higher net contribution per dollar, matching the request's objective.
        return (cell.get("cost_per_outcome") is None, cell.get("cost_per_outcome") or 1e9)
    # Default: maximize qualifying outcomes.
    return (cell.get("outcomes") is None, -(cell.get("outcomes") or -1))


def allocate(cells, budget, objective):
    """Global greedy by priority. Each cell is capped by its per-ad limit
    (min of scope cap and ad limit); scopes share a single cap; the global
    budget is the final constraint. Stops when the budget is exhausted so the
    leftover becomes `unallocated_budget_usd`."""
    fundable = [c for c in cells if c["fundable"]]
    fundable.sort(key=lambda c: _priority(c, objective))
    scope_rem = {}
    for c in fundable:
        scope_rem.setdefault(c["scope_id"], c["scope_max"])

    allocs = []
    budget_left = int(round(float(budget)))
    for c in fundable:
        give = min(int(round(c["cap"])), int(round(scope_rem.get(c["scope_id"], 0))), budget_left)
        if give > 0:
            allocs.append(
                {"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]}, "allocation_usd": give}
            )
            scope_rem[c["scope_id"]] -= give
            budget_left -= give
    return allocs, budget_left
