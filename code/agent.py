"""Agent layer: turns pooled evidence + the deterministic plan into the
natural-language / structured JSON columns. The model (if configured) would
perform this judgment; here it is implemented as evidence-driven heuristics so
the solution runs with zero external dependencies.
"""
import re

import retrieval as R
import engine as E


def fmt_ms(ms):
    if ms is None:
        return ""
    s = ms / 1000.0
    m = int(s // 60)
    sec = int(s % 60)
    return "%02d:%02d" % (m, sec)


def primary_spec(objective):
    o = (objective or "").lower()
    if "cost" in o:
        return ("cost_per_outcome", "USD")
    if "value" in o:
        return ("net_value_usd", "USD")
    return ("qualifying_outcomes", "count")


def decision_metrics(cells, request):
    """Emit one metric record per ad/scope, aggregating delivery-level evidence."""
    pname, punit = primary_spec(request["objective"])
    groups = {}
    for c in cells:
        groups.setdefault((c["ad_id"], c["scope_id"]), []).append(c)
    out = []
    for (ad_id, scope_id), group in sorted(groups.items()):
        outcome_statuses = [c.get("outcome_status") or "unavailable" for c in group]
        if all(s == "confirmed" for s in outcome_statuses):
            primary_status = "confirmed"
        elif any(s == "confirmed" for s in outcome_statuses):
            primary_status = "partial_window"
        elif any(s == "pending" for s in outcome_statuses):
            primary_status = "pending"
        else:
            primary_status = "unavailable"
        total_outcomes = sum(float(c.get("outcomes") or 0) for c in group)
        total_spend = sum(float(c.get("spend") or 0) for c in group)
        if primary_status != "confirmed":
            primary_value = None
        elif pname == "cost_per_outcome":
            primary_value = round(total_spend / total_outcomes, 2) if total_outcomes > 0 else None
        elif pname == "net_value_usd":
            vals = [c.get("net_value") for c in group]
            primary_value = round(sum(vals), 2) if all(v is not None for v in vals) else None
        else:
            primary_value = total_outcomes

        sec_statuses = [c.get("sec_status") or "unavailable" for c in group]
        sec_num = sum(float(c.get("sec_num") or 0) for c in group if c.get("sec_status") == "confirmed")
        sec_den = sum(float(c.get("sec_den") or 0) for c in group if c.get("sec_status") == "confirmed")
        if all(s == "confirmed" for s in sec_statuses) and sec_den > 0:
            secondary_status = "confirmed"
            sec_rate = round(100.0 * sec_num / sec_den, 2)
        elif any(s == "confirmed" for s in sec_statuses):
            secondary_status = "partial_window"
            sec_rate = round(100.0 * sec_num / sec_den, 2) if sec_den > 0 else None
        elif any(s == "pending" for s in sec_statuses):
            secondary_status, sec_rate = "pending", None
        else:
            secondary_status, sec_rate = "unavailable", None
        primary = {"name": pname, "value": primary_value, "unit": punit, "status": primary_status}
        secondary = {
            "name": request["secondary_metric"], "value": sec_rate, "unit": "percent",
            "status": secondary_status, "operator": request.get("secondary_operator", "<="),
            "limit": request.get("secondary_limit_pct"), "meets_limit": E.meets_limit(sec_rate, request),
        }
        out.append({"ad_variant_id": ad_id, "scope": {"scope_id": scope_id},
                    "primary": primary, "secondary": secondary})
    return out


def creative_recommendations(cells, request, as_of):
    recs = []
    seen = set()
    # video ads: best segment by CTA engagement -> recommend opening with it
    vid_cells = [c for c in cells if (c.get("media_path") or "").endswith(".mp4")]
    for c in vid_cells:
        segs = [s for s in R.video_for([c["delivery_id"]]) if s["reported_on"] <= as_of]
        if not segs:
            continue
        best = max(segs, key=lambda s: (s.get("cta_clicks") or 0))
        key = (c["ad_id"], c["scope_id"])
        if key in seen:
            continue
        seen.add(key)
        ref = "%s-%s" % (fmt_ms(best["segment_start_ms"]), fmt_ms(best["segment_end_ms"]))
        recs.append(
            {
                "ad_variant_id": c["ad_id"],
                "element": "video opening",
                "reference": ref,
                "proposed_change": "Open with the segment that earned the most CTA clicks (%d) at %s."
                % (best.get("cta_clicks") or 0, ref),
                "reason": "Segment engagement shows the strongest CTA response in this window; lead with it.",
                "source_id": best["segment_report_id"],
            }
        )
    # text/image ads: surface creative issues from ad-limit reasons
    for c in cells:
        if c["ad_id"] in seen:
            continue
        lim = next((l for l in R.ad_limits(c["scope_id"], as_of) if l["ad_id"] == c["ad_id"]), None)
        if lim and lim.get("reason"):
            recs.append(
                {
                    "ad_variant_id": c["ad_id"],
                    "element": "creative copy",
                    "reference": lim["reason"],
                    "proposed_change": lim["reason"],
                    "reason": "Creative detail flagged in the placement limit; edit before funding.",
                    "source_id": lim["limit_id"],
                }
            )
            seen.add(c["ad_id"])
    return recs


def comparisons(cells, request, as_of, allocs):
    out = []
    delivery_ids = [c["delivery_id"] for c in cells]
    # A/B assignment records are evidence too: hide reports published after the cutoff.
    ab = [r for r in R.ab_for(delivery_ids) if r.get("reported_on") and r["reported_on"] <= as_of]
    by_comp = {}
    for r in ab:
        by_comp.setdefault(r["comparison_id"], []).append(r)
    for comp_id, arms in by_comp.items():
        if len(arms) < 2:
            continue
        varied = []
        held = []
        for a in arms:
            if a.get("changed_element"):
                varied.append(re.sub(r"\s+", " ", a["changed_element"])[:160])
            if a.get("held_fixed"):
                held.append(re.sub(r"\s+", " ", a["held_fixed"])[:160])
        # compute per-arm result from deliveries
        findings = []
        for a in arms:
            d = next((c for c in cells if c["delivery_id"] == a["delivery_id"]), None)
            if d is None:
                continue
            cp = d.get("cost_per_outcome")
            sr = d.get("sec_rate")
            findings.append(
                "%s: cost/per outcome %s, %s %s%% (meets limit %s)"
                % (
                    a["arm_id"],
                    ("$%.2f" % cp) if cp else "n/a",
                    request["secondary_metric"],
                    sr if sr is not None else "n/a",
                    E.meets_limit(sr, request),
                )
            )
        out.append(
            {
                "status": "analyzed",
                "comparison_id": comp_id,
                "arms": [a["arm_id"] for a in arms],
                "varied": varied or ["compare variants"],
                "held_fixed": held or ["audience", "placement", "offer"],
                "finding": " ".join(findings),
            }
        )
    # propose a test when the question asks and no completed test exists
    q = (request.get("question") or "").lower()
    if ("propose" in q or "test" in q) and not out:
        # find a scope without a completed test
        tested_scope_ids = {c["scope_id"] for c in cells if c["delivery_id"] in {a["delivery_id"] for a in ab}}
        target = next((c for c in cells if c["scope_id"] not in tested_scope_ids), None)
        scope_id = target["scope_id"] if target else (cells[0]["scope_id"] if cells else None)
        entry = {
            "status": "proposed",
            "comparison_id": None,
            "arms": ["current opening", "test opening"],
            "varied": ["opening scene"],
            "held_fixed": [scope_id or "audience", "copy", "CTA", "offer", "placement"],
            "decision_rule": "Switch if the edit lowers %s and %s stays %s %s after both arms settle."
            % (
                primary_spec(request["objective"])[0],
                request["secondary_metric"],
                request.get("secondary_operator", "<="),
                request.get("secondary_limit_pct"),
            ),
        }
        # test cost if present in question
        m = re.search(r"\$([0-9]+(?:\.[0-9]+)?)\s*(?:block|test|each)", request.get("question", ""))
        if m:
            entry["estimated_cost_usd"] = float(m.group(1))
        out.append(entry)
    return out


def evidence_refs(cells, request, allocs, comps, recs):
    refs = []
    refs.append({"source_id": request["case_id"], "detail": "Remaining budget $%s and %s limit %s%s"
                 % (request["budget_usd"], request["secondary_metric"], request.get("secondary_operator", "<="), request["secondary_limit_pct"])})
    for c in cells:
        if c.get("outcome_report_id"):
            refs.append({"source_id": c["outcome_report_id"], "detail": "%s produced %s qualifying outcomes in %s"
                         % (c["ad_id"], c.get("outcomes"), c["scope_id"])})
        if c.get("sec_report_id"):
            refs.append({"source_id": c["sec_report_id"], "detail": "%s %s rate %s%% in %s"
                         % (c["ad_id"], request["secondary_metric"], c.get("sec_rate"), c["scope_id"])})
        if c.get("ad_limit_id"):
            refs.append({"source_id": c["ad_limit_id"], "detail": "%s capped at $%s in %s"
                         % (c["ad_id"], c["ad_limit"], c["scope_id"])})
        refs.append({"source_id": c["scope_id"], "detail": "Allocation limit $%s" % c["scope_max"]})
    for comp in comps:
        if comp.get("comparison_id"):
            refs.append({"source_id": comp["comparison_id"], "detail": "Completed comparison for the campaign"})
    for r in recs:
        if r.get("source_id"):
            refs.append({"source_id": r["source_id"], "detail": "Creative evidence for %s" % r.get("element")})
    # de-dup by source_id
    seen = set()
    uniq = []
    for r in refs:
        if r["source_id"] in seen:
            continue
        seen.add(r["source_id"])
        uniq.append(r)
    return uniq


def rationale(cells, request, allocs, unallocated):
    funded = [a for a in allocs]
    if not funded:
        return ("No placement met the eligibility, confirmed-outcome, and %s limit requirements at the %s cutoff, "
                "so the full budget is left unallocated." % (request["secondary_metric"], request["as_of"]))
    funded_cells = [c for c in cells if any(a["ad_variant_id"] == c["ad_id"] and a["scope"]["scope_id"] == c["scope_id"] for a in funded)]
    parts = []
    for c in funded_cells:
        parts.append("%s in %s ($%s, %s %s%%)" % (c["ad_id"], c["scope_id"], dict((a["ad_variant_id"], a["allocation_usd"]) for a in funded).get(c["ad_id"]), request["secondary_metric"], c.get("sec_rate")))
    return ("Fund %s to improve %s while keeping %s %s %s. Unallocated $%s reflects unsupported capacity at the %s cutoff."
            % (", ".join(parts), request["objective"], request["secondary_metric"], request.get("secondary_operator", "<="), request["secondary_limit_pct"], unallocated, request["as_of"]))


def build_plan(request):
    as_of = request["as_of"]
    cells = E.build_cells(request)
    allocs, unallocated = E.allocate(cells, request["budget_usd"], request["objective"])
    dm = decision_metrics(cells, request)
    recs = creative_recommendations(cells, request, as_of)
    comps = comparisons(cells, request, as_of, allocs)
    refs = evidence_refs(cells, request, allocs, comps, recs)
    rat = rationale(cells, request, allocs, unallocated)
    # match the reference ordering: by scope_id descending, then ad_id
    allocs.sort(key=lambda a: (-int(a["scope"]["scope_id"].split("_")[1]), a["ad_variant_id"]))
    return {
        "case_id": request["case_id"],
        "allocations_json": allocs,
        "unallocated_budget_usd": int(unallocated),
        "decision_metrics_json": dm,
        "creative_recommendations_json": recs,
        "comparisons_json": comps,
        "evidence_refs_json": refs,
        "rationale": rat,
    }
