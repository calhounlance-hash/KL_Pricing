"""Leasing funnel and lease pace (LC 2026-12-18).

Prices each floor plan off how fast it is actually leasing against how fast it needs to lease, and
uses the funnel (leads -> tours -> applications -> leases -> move-ins) to tell *why* a plan is slow.

Data (all Entrata, PII-free):
- leads: guest cards from getLeads (created date, desired plan / bedrooms). Renewal records excluded.
- tours: getLeadEvents. A prospect counts as toured on the date of an agent tour (type 78) or walk-in
  (type 9) that was not missed, cancelled or rescheduled, a completed appointment (17), or a booked
  self-guided tour appointment (Entrata does not record whether a self-guided tour happened).
- applications and leases: getLeases. Applications by application date (one per unit), new leases by
  signed date (renewals and month-to-month rollovers excluded), move-ins by actual move-in date.

Per plan, for the last ``recent_weeks``:

    actual pace   = (new leases signed + applicant_weight x live applications) per week,
                    shrunk toward the required pace by ``prior_weeks`` of on-target leasing so that
                    one lease more or less in a small plan does not swing the price.
    required pace = lease-up: units still needed to reach the stabilized threshold, spread over the
                    weeks left in the lease-up target (leaseup_plan.target_months from the first lease).
                    stabilized: exposed units over the budget vacancy, plus move-outs not yet on notice,
                    over the next ``horizon_days``; never below normal turnover.
    pace ratio    = actual / required.

    price move    = pace_sensitivity x ln(pace ratio), capped at +/- max_adjust_pct.

When a plan is slow, the funnel decides how much of the cut to take (LC's dead-market rule: don't keep
cutting when price is not what is holding leasing back):
- traffic ratio    = recent leads per week vs the plan's own seasonal baseline (or none, for new sites).
- conversion ratio = recent lead-to-application rate vs baseline (own history, else benchmarks).
- Converting normally but short on traffic -> only ``traffic_limited_share`` of the cut (marketing issue).
- Converting poorly -> the full cut (price or value is losing prospects at the tour/application step).
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta

from .config import Config

NEW_LEASE_INTERVALS = {"Application", "Transfer", None}
SIGNED_STATUSES = {3, 4, 5, 6}
TOUR_BAD_RESULTS = {"Missed", "Cancelled", "Rescheduled", "No Show"}


def _d(s):
    return date.fromisoformat(s[:10]) if s else None


def _clip(x, lo, hi):
    return max(lo, min(hi, x))


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


# Attribution ---------------------------------------------------------------------------------------

class PlanMap:
    """Maps leads, tours and leases to the priced floor plans."""

    def __init__(self, units: list[dict], plans: list[str], bedrooms: dict[str, float]):
        self.plans = plans
        self.count = {p: sum(1 for u in units if u["floorplan"] == p) for p in plans}
        tot = sum(self.count.values()) or 1
        self.share = {p: self.count[p] / tot for p in plans}
        self.space = {str(u.get("unit_space_id")): u["floorplan"] for u in units if u["floorplan"] in plans}
        self.fp_id = {str(u.get("floorplan_id")): u["floorplan"] for u in units if u["floorplan"] in plans}
        self.beds = bedrooms

    def by_beds(self, beds) -> dict[str, float]:
        match = [p for p in self.plans if beds is not None and int(self.beds.get(p) or -1) == int(beds)]
        if not match:
            return dict(self.share)
        tot = sum(self.count[p] for p in match) or 1
        return {p: self.count[p] / tot for p in match}

    def lead(self, l: dict) -> dict[str, float]:
        if l.get("desired_floorplan") in self.plans:
            return {l["desired_floorplan"]: 1.0}
        for key, table in (("desired_unit_space_id", self.space), ("desired_floorplan_id", self.fp_id)):
            p = table.get(str(l.get(key)))
            if p:
                return {p: 1.0}
        beds = l.get("desired_bedrooms")
        if beds is None and l.get("desired_floorplan"):
            # An unpriced plan (e.g. Greenway "1 BR Classic"): use the bedroom count in its name.
            tok = str(l["desired_floorplan"]).split()[0]
            beds = int(tok) if tok.isdigit() else None
        return self.by_beds(beds)


# Event extraction ----------------------------------------------------------------------------------

def lead_rows(leads: list[dict], pm: PlanMap, skip_prefixes: tuple) -> list[tuple[date, dict, str]]:
    out = []
    seen = set()
    for l in leads:
        d = _d(l.get("created_on"))
        if not d or (l.get("status") or "").startswith(skip_prefixes) or l.get("application_id") in seen:
            continue
        seen.add(l.get("application_id"))
        out.append((d, pm.lead(l), l.get("application_id")))
    return out


def tour_rows(events: list[dict], pm: PlanMap, lead_plan: dict[str, dict], today: date) -> list[tuple[date, dict]]:
    """First qualifying tour per prospect."""
    first: dict[str, tuple[date, dict]] = {}
    for e in events:
        res = e.get("result")
        if res in TOUR_BAD_RESULTS:
            continue
        t = e.get("type_id")
        if t in (78, 9):
            d = _d(e.get("date"))
        elif t == 17 and (res == "Completed" or e.get("self_guided")):
            d = _d(e.get("appointment_date")) or _d(e.get("date"))
        else:
            continue
        if not d or d > today:
            continue
        plans = {}
        for s in e.get("unit_space_ids") or []:
            if pm.space.get(str(s)):
                plans = {pm.space[str(s)]: 1.0}
                break
        aid = str(e.get("application_id"))
        plans = plans or lead_plan.get(aid) or dict(pm.share)
        if aid not in first or d < first[aid][0]:
            first[aid] = (d, plans)
    return list(first.values())


def lease_rows(leases: list[dict], pm: PlanMap, today: date):
    """(applications, signed new leases, move-ins) as (date, plan weights) lists."""
    apps, signed, moveins = [], [], []
    seen_app = set()
    for l in leases:
        if l.get("interval_type") not in NEW_LEASE_INTERVALS:
            continue
        plan = {l["floorplan"]: 1.0} if l.get("floorplan") in pm.plans else None
        # Leases on unpriced plans count for the property but not for any priced plan.
        w = plan or {}
        ad = _d(l.get("application_date"))
        key = (str(l.get("unit_id") or l["lease_id"]), ad)
        if ad and ad <= today and key not in seen_app and l["status_id"] != 2:
            seen_app.add(key)
            apps.append((ad, w or ({} if l.get("floorplan") else dict(pm.share)), l))
        if l["status_id"] in SIGNED_STATUSES:
            sd = _d(l.get("signed_date")) or _d(l.get("lease_start"))
            if sd and sd <= today:
                signed.append((sd, w))
            md = _d(l.get("move_in_date"))
            if md and md <= today:
                moveins.append((md, w))
    return apps, signed, moveins


# Main ------------------------------------------------------------------------------------------------

def funnel_signals(cfg: Config, units: list[dict], leases: list[dict], leads: list[dict] | None,
                   events: list[dict] | None, plans: list[str], stage: str, leased_by_plan: dict[str, set],
                   season: dict, today: date) -> dict:
    fc = cfg.section("funnel")
    lc = cfg.section("leaseup")
    dc = cfg.section("demand")
    ec = cfg.section("expirations")
    skip = tuple(cfg.section("traffic").get("exclude_status_prefixes", []))
    beds = {p: (cfg.floorplans[p].bedrooms if p in cfg.floorplans else None) for p in plans}
    pm = PlanMap(units, plans, beds)

    L = lead_rows(leads or [], pm, skip)
    lead_plan = {aid: w for _, w, aid in L if aid}
    T = tour_rows(events or [], pm, lead_plan, today)
    A, S, M = lease_rows(leases, pm, today)

    rw = int(fc["recent_weeks"])
    recent_start = today - timedelta(days=7 * rw)
    base_end = recent_start
    base_start = base_end - timedelta(days=7 * int(fc["baseline_weeks"]))

    def tally(rows, lo, hi):
        out = defaultdict(float)
        tot = 0.0
        for row in rows:
            d, w = row[0], row[1]
            if lo < d <= hi:
                tot += 1
                for p, x in w.items():
                    out[p] += x
        return out, tot

    first_lead = min((d for d, _, _ in L), default=None)
    first_tour = min((d for d, _ in T), default=None)
    have_traffic = first_lead is not None
    base_lo = max(base_start, first_lead - timedelta(days=1)) if first_lead else base_start
    base_weeks = max(0.0, (base_end - base_lo).days / 7)

    rec = {k: tally(rows, recent_start, today) for k, rows in (("leads", L), ("tours", T), ("apps", A), ("signed", S),
                                                               ("moveins", M))}
    base = {k: tally(rows, base_lo, base_end) for k, rows in (("leads", L), ("tours", T), ("apps", A), ("signed", S))}

    # Seasonal adjustment: baseline leads per week scaled to the recent window's season.
    def avg_index(lo: date, hi: date) -> float:
        days = max(1, (hi - lo).days)
        return sum(season["index"][(lo + timedelta(days=i)).month] for i in range(days)) / days
    season_ratio = avg_index(recent_start, today) / avg_index(base_lo, base_end) if base_weeks >= 1 else 1.0

    # Property conversion baselines: own history when there is enough, else benchmarks.
    b_leads, b_tours, b_apps = base["leads"][1], base["tours"][1], base["apps"][1]
    own_tours_tracked = first_tour is not None and first_tour <= base_end
    k = float(fc["benchmark_strength"])
    bm_lt, bm_ta = fc["benchmark_lead_to_tour"], fc["benchmark_tour_to_app"]
    prop_lt = (b_tours + k * bm_lt) / (b_leads + k) if own_tours_tracked else bm_lt
    prop_ta = (b_apps + k * bm_ta) / (b_tours + k) if own_tours_tracked else bm_ta
    prop_la = (b_apps + k * bm_lt * bm_ta) / (b_leads + k)
    # Application -> signed lease, own history shrunk toward leaseup.applicant_weight.
    b_signed = base["signed"][1]
    ak = float(fc["app_strength"])
    app_weight = (b_signed + ak * lc["applicant_weight"]) / (b_apps + ak)
    prop_al = app_weight
    baseline_source = ("own history" if b_leads >= fc["min_baseline_leads"] else
                       "industry placeholder benchmarks" if b_leads < 1 else "own history blended with benchmarks")

    out_plans = {}
    pk = float(fc["plan_strength"])
    budget = cfg.prop.get("budget_occupancy") or cfg.section("occupancy").get("budget_occupancy") or 0.95
    turnover = 1 - float(ec.get("renewal_rate", 0.5))
    for p in plans:
        n_units = pm.count[p]
        r_leads, r_tours, r_apps = rec["leads"][0][p], rec["tours"][0][p], rec["apps"][0][p]
        r_signed, r_moveins = rec["signed"][0][p], rec["moveins"][0][p]
        # Live applications: applied in the window, not yet signed or cancelled, move-in not long past
        # (Entrata keeps abandoned applications open as "Applicant").
        live_apps = len({str(l.get("unit_id") or l["lease_id"]) for d, w, l in A
                         if recent_start < d <= today and l["status_id"] == 1 and p in w
                         and (_d(l.get("lease_start")) or today) >= today - timedelta(days=fc["stale_application_days"])})

        # Required pace (leases per week) --------------------------------------------------------
        leased = len(leased_by_plan.get(p, set()))
        if stage == "lease_up":
            target_units = math.ceil(n_units * lc["stabilized_threshold"])
            need = max(0, target_units - leased)
            starts = [d for d, _ in S] + [d for d, _, _ in A]
            start = min(starts) if starts else today
            deadline = start + timedelta(days=30.44 * cfg.section("leaseup_plan")["target_months"])
            weeks_left = max(float(fc["min_weeks_left"]), (deadline - today).days / 7)
            required = need / weeks_left
            req_note = (f"{need} more leases to reach {lc['stabilized_threshold']:.0%} of {n_units} units by "
                        f"{deadline:%b %Y} ({cfg.section('leaseup_plan')['target_months']} months from the first lease)")
        else:
            H = int(fc["horizon_days"])
            horizon = today + timedelta(days=H)
            plan_ids = {str(u["unit_id"]) for u in units if u["floorplan"] == p}
            notice = {str(l["unit_id"]) for l in leases if l["status_id"] == 5 and str(l.get("unit_id")) in plan_ids
                      and (_d(l.get("lease_end")) or horizon) <= horizon}
            pre = {str(l["unit_id"]) for l in leases if l["status_id"] == 3 and str(l.get("unit_id")) in plan_ids}
            vacant = plan_ids - leased_by_plan.get(p, set())
            exposed = len((vacant | notice) - pre)
            allowed = (1 - budget) * n_units
            unannounced = n_units * turnover * H / 365 * fc["unannounced_share"]
            need = max(0.0, exposed - allowed) + unannounced
            floor = n_units * turnover / 52 * season["index"][today.month]
            required = max(floor, need / (H / 7))
            req_note = (f"{exposed} exposed vs {allowed:.1f} allowed at {budget:.1%} budget occupancy, plus "
                        f"~{unannounced:.1f} move-outs not yet on notice, over {H} days")

        # Actual pace, shrunk toward required -----------------------------------------------------
        raw_pace = (r_signed + app_weight * live_apps) / rw
        pw = float(fc["prior_weeks"])
        pace = (raw_pace * rw + required * pw) / (rw + pw)
        ratio = pace / required if required > 0 else (2.0 if raw_pace > 0 else 1.0)
        ratio = _clip(ratio, 0.25, 4.0)
        adj = _clip(fc["pace_sensitivity"] * math.log(ratio), -fc["max_adjust_pct"], fc["max_adjust_pct"])

        # Funnel diagnosis -----------------------------------------------------------------------
        b_lead_p = base["leads"][0][p]
        base_lpw = b_lead_p / base_weeks * season_ratio if base_weeks >= fc["min_baseline_weeks"] else None
        r_lpw = r_leads / rw
        traffic_ratio = (r_lpw / base_lpw) if base_lpw else None
        plan_la = (base["apps"][0][p] + pk * prop_la) / (b_lead_p + pk) if base_weeks >= 1 else prop_la
        rec_la = (r_apps + pk * plan_la) / (r_leads + pk)          # shrunk toward the plan's baseline
        conv_ratio = rec_la / plan_la if plan_la else 1.0
        lt = (r_tours + pk * prop_lt) / (r_leads + pk)
        ta = (r_apps + pk * prop_ta) / (r_tours + pk)
        # Applications that became signed leases in the window (signed leases / applications), shrunk.
        al = (r_signed + ak * prop_al) / (r_apps + ak)
        close_ratio = al / prop_al if prop_al else 1.0

        share = 1.0
        diag = ""
        poor = fc["poor_conversion_ratio"]
        if adj < 0:
            hold = fc["traffic_limited_share"]
            if conv_ratio <= poor:
                diag = "traffic is there but prospects are not applying: price/value is the likely issue"
            elif close_ratio <= poor:
                share = hold
                diag = ("prospects are applying at a normal rate but applications are not turning into signed leases; "
                        "check screening, approvals and follow-up before cutting price")
            elif traffic_ratio is not None and traffic_ratio < 1.0 or traffic_ratio is None and conv_ratio >= 1.0:
                t = _clip((conv_ratio - poor) / (1.0 - poor), 0.0, 1.0)
                share = 1 - t * (1 - hold)
                diag = ("prospects are converting normally; leasing is short on traffic, so most of the cut is held "
                        "(fix marketing before price)")
            else:
                diag = "traffic and conversion are near normal, but not enough leases for the units to fill"
        elif adj > 0:
            diag = "signed leases plus live applications are ahead of what the plan needs to fill"
        final = adj * share

        out_plans[p] = {
            "units": n_units, "leased": leased,
            "recent_weeks": rw, "leads": round(r_leads, 1), "tours": round(r_tours, 1), "applications": round(r_apps, 1),
            "live_applications": live_apps, "signed": round(r_signed, 1), "move_ins": round(r_moveins, 1),
            "leads_per_week": round(r_lpw, 2), "baseline_leads_per_week": round(base_lpw, 2) if base_lpw else None,
            "traffic_ratio": round(traffic_ratio, 2) if traffic_ratio is not None else None,
            "lead_to_tour": round(lt, 3), "tour_to_app": round(ta, 3),
            "lead_to_app": round(rec_la, 3), "baseline_lead_to_app": round(plan_la, 3),
            "app_to_lease": round(al, 3), "baseline_app_to_lease": round(prop_al, 3), "close_ratio": round(close_ratio, 2),
            "conversion_ratio": round(conv_ratio, 2),
            "pace_per_week": round(raw_pace, 2), "smoothed_pace_per_week": round(pace, 2),
            "required_per_week": round(required, 2), "pace_ratio": round(ratio, 2), "required_note": req_note,
            "raw_adj_pct": round(adj, 4), "cut_share_kept": round(share, 2), "adj_pct": round(final, 4),
            "diagnosis": diag,
        }

    weekly = weekly_rows(L, T, A, S, M, today, int(fc["weekly_rows"]))
    return {
        "enabled": True, "as_of": today.isoformat(), "recent_weeks": rw, "plans": out_plans, "weekly": weekly,
        "baseline": {"source": baseline_source, "weeks": round(base_weeks, 1), "leads": b_leads, "tours": b_tours,
                     "applications": b_apps, "lead_to_tour": round(prop_lt, 3), "tour_to_app": round(prop_ta, 3),
                     "lead_to_app": round(prop_la, 3), "signed": b_signed,
                     "app_to_lease": round(prop_al, 3), "season_ratio": round(season_ratio, 3),
                     "first_lead": first_lead.isoformat() if first_lead else None,
                     "first_tour": first_tour.isoformat() if first_tour else None},
        "property_recent": {k: v[1] for k, v in rec.items()},
        "have_traffic": have_traffic,
    }


def weekly_rows(L, T, A, S, M, today: date, n: int) -> list[dict]:
    end = week_start(today)
    weeks = [end - timedelta(days=7 * i) for i in range(n - 1, -1, -1)]
    rows = []
    for ws in weeks:
        we = ws + timedelta(days=7)

        def c(rows_):
            return sum(1 for r in rows_ if ws <= r[0] < we)
        rows.append({"week_of": ws.isoformat(), "leads": c(L), "tours": c(T), "applications": c(A),
                     "leases_signed": c(S), "move_ins": c(M), "partial_week": we > today + timedelta(days=1)})
    return rows
