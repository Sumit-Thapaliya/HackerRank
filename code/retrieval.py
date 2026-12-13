"""Evidence retrieval for the Orchestrate 'Are the Campaigns Working?' agent.

Loads the supplied SQLite stores once, then exposes plain functions that
return records filtered to a request's `as_of` cutoff. Every evidence view is
filtered in exactly one place so no caller can see a future report.
"""
import sqlite3
import os
from collections import defaultdict

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(REPO, "dataset")


def _rows(db, sql, params=()):
    con = sqlite3.connect(os.path.join(DATA, db))
    con.row_factory = sqlite3.Row
    out = [dict(r) for r in con.execute(sql, params)]
    con.close()
    return out


# ---- load once ----
_SCOPES = _rows("case_scopes.sqlite", "select * from case_scopes")
_DELIV = _rows("delivery_report.sqlite", "select * from delivery_report")
_ADS = {a["ad_id"]: a for a in _rows("ads.sqlite", "select * from ads")}
_OUT = _rows("outcome_reports.sqlite", "select * from outcome_reports")
_SEC = _rows("secondary_reports.sqlite", "select * from secondary_reports")
_ADL = _rows("ad_limits.sqlite", "select * from ad_limits")
_AB = _rows("ab_tests.sqlite", "select * from ab_tests")
_VID = _rows("video_segment_metrics.sqlite", "select * from video_segment_metrics")

_SCOPE_BY_ID = {s["scope_id"]: s for s in _SCOPES}
SCOPES_BY_CASE = defaultdict(list)
for s in _SCOPES:
    SCOPES_BY_CASE[s["case_id"]].append(s)
DELIV_BY_SCOPE = defaultdict(list)
for d in _DELIV:
    DELIV_BY_SCOPE[d["scope_id"]].append(d)

# Rows whose measurement definition marks them as non-authoritative are skipped.
SKIP_DEF = ("dashboard", "operational", "provisional", "export")


def _confirmed(rows, as_of):
    """Newest visible report at or before the cutoff, skipping non-authoritative
    measurement definitions. Returns None when nothing usable exists."""
    good = []
    for r in rows:
        # Unknown report dates cannot safely be treated as visible at the cutoff.
        if not r.get("reported_on") or r["reported_on"] > as_of:
            continue
        # NULL settles_on is common and is not itself a reason to discard a
        # report. An explicit settlement date after cutoff is still pending.
        if r.get("settles_on") and r["settles_on"] > as_of:
            continue
        md = (r.get("measurement_definition") or "").lower()
        if any(k in md for k in SKIP_DEF):
            continue
        good.append(r)
    if not good:
        return None
    good.sort(key=lambda r: r.get("reported_on") or "")
    return good[-1]


# ---- public API ----
def scope(scope_id):
    return _SCOPE_BY_ID.get(scope_id)


def eligible_scope_ids(case_id):
    return [
        s["scope_id"]
        for s in SCOPES_BY_CASE.get(case_id, [])
        if s["eligible"] == 1 and s["max_spend_usd"] is not None
    ]


def deliveries(scope_id):
    return DELIV_BY_SCOPE.get(scope_id, [])


def ad(ad_id):
    return _ADS.get(ad_id)


def outcome_report(delivery_id, event, as_of):
    cand = [r for r in _OUT if r["delivery_id"] == delivery_id and r["event"] == event]
    return _confirmed(cand, as_of)


def secondary_report(delivery_id, metric, as_of):
    cand = [r for r in _SEC if r["delivery_id"] == delivery_id and r["metric"] == metric]
    return _confirmed(cand, as_of)


def report_pending(delivery_id, field, value, as_of):
    """True only when a pre-cutoff report is explicitly unsettled past cutoff."""
    source = _OUT if field == "event" else _SEC
    for r in source:
        if r.get("delivery_id") != delivery_id or r.get(field) != value:
            continue
        if not r.get("reported_on") or r["reported_on"] > as_of:
            continue
        if not r.get("settles_on") or r["settles_on"] <= as_of:
            continue
        if field == "event":
            md = (r.get("measurement_definition") or "").lower()
            if any(k in md for k in SKIP_DEF):
                continue
        return True
    return False


def ad_limits(scope_id, as_of):
    return [
        l for l in _ADL
        if l["scope_id"] == scope_id
        and l.get("reported_on") and l["reported_on"] <= as_of
        and l.get("effective_on") and l["effective_on"] <= as_of
    ]


def ab_for(delivery_ids):
    s = set(delivery_ids)
    return [r for r in _AB if r["delivery_id"] in s]


def video_for(delivery_ids):
    s = set(delivery_ids)
    return [r for r in _VID if r["delivery_id"] in s]


def brief(campaign_id):
    p = os.path.join(DATA, "campaign_briefs", campaign_id + ".md")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return f.read()
    return ""


def all_requests(path=None):
    import csv

    path = path or os.path.join(DATA, "marketing_requests.csv")
    out = []
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out.append(row)
    return out


def sample_requests():
    return all_requests(os.path.join(DATA, "sample_marketing_requests.csv"))
