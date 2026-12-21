"""Lease term and expiration management (LC 2026-12-18).

Three pieces, all driven by config/defaults.toml:

1. Seasonality. A demand index by calendar month (1.0 = average month). The default shape is
   US lease starts; the property's own Entrata traffic is blended in as history builds. The index
   moves new-lease prices a little (more demand at move-in, higher rent) and sets how long a unit
   sits empty if a lease ends in that month.

2. Expiration profile. How many leases end in each calendar month, as a share of all units, against
   a monthly cap (LC's seasonal caps, or caps derived from traffic). Current, future and pending
   leases count; month-to-month leases spread over the year. In a lease-up, units not yet leased are
   projected to lease from their delivery date at the target pace on a 12-month term, so the
   first-year expiration wave shows up before it is signed.

3. Term pricing. Every offered term (9, 12, 15, 18, 24 months) is priced off the 12-month rent:

       term rent = 12-month rent x (1 + turnover + exposure + lock-in)  (+ move-in delay)

   - turnover: the expected cost of the move-out at the end of the term (make-ready, leasing and
     vacant days, which depend on the season it ends in) spread over the term's months, versus the
     same for a 12-month lease. Short terms and winter endings cost more.
   - exposure: a premium when the term would end in a month already over its cap, a small
     discount when it ends in a month with room.
   - lock-in: a term past 12 months gives up the renewal increase the market would have allowed
     (market_growth_pct), unless an optional built-in step-up at month 13 recovers it.
   - move-in delay: a later move-in on a ready unit loses rent days, recovered over the term.

   The term with the lowest rent is the one the property most wants; it is flagged "promote".
"""
from __future__ import annotations

import math

import calendar
from collections import Counter, defaultdict
from datetime import date, timedelta

from .config import Config

MONTH_KEYS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
LEASED_STATUSES = {3, 4, 5}


def _d(s):
    return date.fromisoformat(s) if s else None


def _clip(x, lo, hi):
    return max(lo, min(hi, x))


def add_months(d: date, n: int) -> date:
    """Same day n months later (clamped to month end); a lease from d for n months ends the day before."""
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def lease_end(start: date, term: int) -> date:
    return add_months(start, term) - timedelta(days=1)


def _by_month(table: dict) -> dict[int, float]:
    return {i + 1: float(table[k]) for i, k in enumerate(MONTH_KEYS)}


# 1. Seasonality ----------------------------------------------------------------------------------

def seasonal_index(cfg: Config, leads: list[dict] | None, today: date) -> dict:
    sc = cfg.section("seasonality")
    tc = cfg.section("traffic")
    default = _by_month(sc["default_share"])
    tot = sum(default.values())
    default = {m: v / tot for m, v in default.items()}

    # Own traffic: guest cards per complete calendar month, renewal records excluded.
    skip = tuple(tc.get("exclude_status_prefixes", []))
    per_month: Counter = Counter()
    for l in leads or []:
        d = _d(l.get("created_on"))
        if not d or (l.get("status") or "").startswith(skip):
            continue
        per_month[(d.year, d.month)] += 1
    complete = sorted(k for k in per_month if k < (today.year, today.month))
    # Ignore leading months before traffic tracking clearly started (under 25% of the median month).
    if complete:
        vals = sorted(per_month[k] for k in complete)
        med = vals[len(vals) // 2]
        while complete and per_month[complete[0]] < 0.25 * med:
            complete.pop(0)
    n_months = len(complete)
    own = None
    weight = 0.0
    if n_months >= sc["min_own_months"]:
        sums, counts = defaultdict(float), defaultdict(int)
        for y, m in complete:
            sums[m] += per_month[(y, m)]
            counts[m] += 1
        avg = {m: sums[m] / counts[m] for m in counts}
        if len(avg) == 12:
            t = sum(avg.values())
            own = {m: v / t for m, v in avg.items()}
            weight = sc["own_weight_max"] * min(1.0, n_months / sc["own_full_weight_months"])
    share = {m: (1 - weight) * default[m] + weight * (own[m] if own else 0) for m in range(1, 13)}
    index = {m: share[m] * 12 for m in range(1, 13)}
    yearly = sum(per_month[k] for k in complete[-12:]) if n_months >= 12 else None
    return {"index": index, "share": share, "default_share": default, "own_share": own,
            "own_weight": round(weight, 3), "own_months": n_months,
            "guest_cards_last_12": yearly,
            "guest_cards_by_month": {f"{y}-{m:02d}": per_month[(y, m)] for y, m in sorted(per_month)}}


def forward_index(season: dict, today: date, days: int) -> float:
    vals = [season["index"][(today + timedelta(days=i)).month] for i in range(max(days, 1))]
    return sum(vals) / len(vals)


def seasonal_price_adj(cfg: Config, season: dict, today: date) -> tuple[float, float]:
    sc = cfg.section("seasonality")
    idx = forward_index(season, today, sc["forward_window_days"])
    adj = _clip(sc["pricing_sensitivity"] * (idx - 1), -sc["max_pricing_adj_pct"], sc["max_pricing_adj_pct"])
    return adj, idx


# 2. Expiration profile ---------------------------------------------------------------------------

def vacancy_cost(cfg: Config, leases: list[dict], today: date) -> dict:
    """What a move-out costs, by the month it happens (LC 2026-12-19).

    For each past move-out, the days until the unit's next move-in and the concession on that next
    lease, so cost = vacant months x rent + concession, as a share of rent. Tracked for every site;
    it feeds the caps only once there is enough of it (``[vacancy_cost]``). Lease-ups have no
    move-outs yet, so they rely on demand and the manual caps.
    """
    vc = cfg.section("vacancy_cost")
    by_unit: dict[str, list[dict]] = {}
    for l in leases:
        if l.get("unit_id") and l.get("status_id") in (3, 4, 5, 6):
            by_unit.setdefault(str(l["unit_id"]), []).append(l)
    events = []
    still_vacant = 0
    firsts = [_d(l.get("move_in_date")) for l in leases if l.get("move_in_date")]
    for ls in by_unit.values():
        ins = sorted((_d(l["move_in_date"]), l) for l in ls if l.get("move_in_date"))
        for l in ls:
            out = _d(l.get("move_out_date"))
            if not out or out > today:
                continue
            nxt = next(((d, n) for d, n in ins if d > out), None)
            if not nxt:
                still_vacant += 1
                continue
            days = (nxt[0] - out).days
            if days > vc.get("max_vacant_days", 180):
                continue  # down unit / rehab, not market vacancy
            rent = float(nxt[1].get("rent") or l.get("rent") or 0)
            if not rent:
                continue
            conc = float(nxt[1].get("concession_total") or 0)
            events.append((out.month, days, conc, (days / 30.44 * rent + conc) / rent))
    hist_months = 0
    outs = [_d(l.get("move_out_date")) for l in leases if l.get("move_out_date")]
    outs = [d for d in outs if d and d <= today]
    if outs:
        first = min(outs)
        hist_months = (today.year - first.year) * 12 + today.month - first.month
    n = len(events)
    overall = sum(e[3] for e in events) / n if n else None
    k = vc.get("shrink_moveouts", 3)
    rows = []
    for m in range(1, 13):
        es = [e for e in events if e[0] == m]
        raw = sum(e[3] for e in es) / len(es) if es else None
        smooth = ((raw or 0) * len(es) + (overall or 0) * k) / (len(es) + k) if overall is not None else None
        ds = sorted(e[1] for e in es)
        rows.append({"month": MONTH_KEYS[m - 1].title(), "move_outs": len(es),
                     "median_vacant_days": ds[len(ds) // 2] if ds else None,
                     "avg_concession": round(sum(e[2] for e in es) / len(es), 2) if es else None,
                     "cost_months_of_rent": round(raw, 2) if raw is not None else None,
                     "cost_smoothed": round(smooth, 2) if smooth is not None else None})
    w = 0.0
    if n and hist_months >= vc.get("min_history_months", 24) and n >= vc.get("min_moveouts", 40):
        w = vc.get("weight_max", 0.4) * min(1.0, hist_months / vc.get("full_history_months", 36)) \
            * min(1.0, n / vc.get("full_moveouts", 100))
    return {"rows": rows, "move_outs": n, "history_months": hist_months, "still_vacant": still_vacant,
            "overall_cost_months": round(overall, 2) if overall is not None else None, "cap_weight": round(w, 3),
            "_cost": {m + 1: r["cost_smoothed"] for m, r in enumerate(rows)}}


def monthly_caps(cfg: Config, season: dict, vac: dict | None = None) -> dict[int, float]:
    caps = _monthly_caps(cfg, season)
    if vac and vac.get("cap_weight") and all(vac["_cost"].values()):
        # Cheaper months to turn a unit get more of the year's expirations.
        total = sum(caps.values())
        inv = {m: 1.0 / vac["_cost"][m] for m in range(1, 13)}
        ti = sum(inv.values())
        w = vac["cap_weight"]
        caps = {m: (1 - w) * caps[m] + w * total * inv[m] / ti for m in range(1, 13)}
    return caps


def _monthly_caps(cfg: Config, season: dict) -> dict[int, float]:
    ec = cfg.section("expirations")
    manual = _by_month(ec["monthly_cap"])
    src = ec.get("cap_source", "manual")
    if src == "manual":
        return manual
    # Traffic caps: the same yearly total as the manual caps, spread by demand. Raw demand is much flatter
    # than LC's caps (peak/trough ~1.4x vs 4x), so it is sharpened (share ** p) until its peak/trough ratio
    # matches the manual caps': the property's own busy months get the big caps, as strongly as LC's shape.
    total = sum(manual.values())
    sh = season["share"]
    p = 1.0
    if ec.get("traffic_cap_sharpness", "match_manual") == "match_manual":
        r_m = max(manual.values()) / max(min(manual.values()), 1e-9)
        r_d = max(sh.values()) / max(min(sh.values()), 1e-9)
        p = math.log(r_m) / math.log(r_d) if r_d > 1.0001 and r_m > 1 else 1.0
    else:
        p = float(ec["traffic_cap_sharpness"])
    wts = {m: sh[m] ** p for m in range(1, 13)}
    tw = sum(wts.values())
    traffic = {m: total * wts[m] / tw for m in range(1, 13)}
    if src == "traffic":
        return traffic
    w = float(ec.get("traffic_cap_weight", 0.5))
    return {m: (1 - w) * manual[m] + w * traffic[m] for m in range(1, 13)}


def window_months(m: int, n: int) -> list[int]:
    """The n calendar months centred on m (n odd), wrapping the year."""
    h = n // 2
    return [((m - 1 + k) % 12) + 1 for k in range(-h, h + 1)]


def window_share_cap(cfg: Config, counts: dict, caps: dict, total: float, m: int, extra: float = 0.0) -> tuple[float, float]:
    """Share of units expiring in the cap window around m (plus ``extra`` leases) and that window's cap.
    A small property can't hold single-month caps (one lease is 1.8 points at 56 units), so caps are
    checked over ``cap_window_months`` (LC 2026-12-19)."""
    n = int(cfg.section("expirations").get("cap_window_months", 1)) or 1
    ms = window_months(m, n)
    return (sum(counts.get(x, 0) for x in ms) + extra) / total, sum(caps[x] for x in ms)


def leaseup_projection(cfg: Config, units: list[dict], leases: list[dict], today: date) -> list[dict]:
    """Units not yet leased, leased in delivery order at the target pace on a standard term."""
    lc = cfg.section("leaseup")
    ec = cfg.section("expirations")
    leased = {str(l["unit_id"]) for l in leases if l["status_id"] in LEASED_STATUSES | {1} and l.get("unit_id")}
    open_units = sorted((max(today, _d(u.get("available_date")) or today), str(u["unit_number"]))
                        for u in units if str(u["unit_id"]) not in leased)
    pace = float(lc["target_leases_per_month"])
    out = []
    for i, (avail, unit) in enumerate(open_units):
        slot = today + timedelta(days=30.44 * (i + 0.5) / pace)
        move_in = max(avail, slot)
        out.append({"unit_number": unit, "projected_move_in": move_in.isoformat(),
                    "projected_end": lease_end(move_in, ec["standard_term"]).isoformat()})
    return out


def expiration_profile(cfg: Config, leases: list[dict], units: list[dict], today: date, stage: str) -> dict:
    """Leases ending in each calendar month (any year) as a share of units, plus the lease-up projection."""
    ec = cfg.section("expirations")
    lc = cfg.section("leaseup")
    total = int(cfg.prop.get("total_units") or len(units)) or 1
    signed: Counter = Counter()
    pending: Counter = Counter()
    mtm = 0
    by_unit: dict[str, tuple] = {}
    for l in leases:
        if l["status_id"] == 5:  # on notice: moving out, not a recurring expiration
            continue
        if l["status_id"] in LEASED_STATUSES:
            if l.get("is_month_to_month") in (1, "1", True) or not l.get("lease_end"):
                mtm += 1
                continue
            end = _d(l["lease_end"])
            if end < today:  # past its end date but still current: effectively month to month
                mtm += 1
                continue
            # One lease per unit: keep the latest end (a future renewal replaces the current lease).
            key = str(l.get("unit_id") or l["lease_id"])
            if key not in by_unit or end > by_unit[key][0]:
                by_unit[key] = (end, "signed")
        elif l["status_id"] == 1 and l.get("lease_end"):
            # Only live applications: applied within the pace window and not starting in the past.
            applied = _d(l.get("application_date"))
            start = _d(l.get("lease_start"))
            if applied and (today - applied).days <= lc.get("pace_window_days", 30) and (not start or start >= today - timedelta(days=14)):
                pending[_d(l["lease_end"]).month] += lc.get("applicant_weight", 0.5)
    for end, _ in by_unit.values():
        signed[end.month] += 1
    projected: Counter = Counter()
    proj_rows: list[dict] = []
    pc = cfg.section("leaseup_plan")
    if stage == "lease_up" and pc.get("enabled", True):
        proj_rows = leaseup_projection(cfg, units, leases, today)
        for r in proj_rows:
            projected[_d(r["projected_end"]).month] += pc["projection_weight"]
    spread = mtm / 12 if ec.get("month_to_month_spread", True) else 0.0
    counts = {m: signed[m] + pending[m] + projected[m] + spread for m in range(1, 13)}
    return {"total_units": total, "counts": counts, "signed": dict(signed), "pending": dict(pending),
            "projected": dict(projected), "month_to_month": mtm,
            "share": {m: counts[m] / total for m in range(1, 13)}, "projection": proj_rows}


# 3. Term pricing ---------------------------------------------------------------------------------

def turnover_cost(cfg: Config, rent: float, end: date, season: dict) -> float:
    ec = cfg.section("expirations")
    downtime = ec["base_downtime_days"] / max(season["index"][(end + timedelta(days=1)).month], 0.3)
    return ec["make_ready_usd"] + ec["marketing_leasing_usd"] + downtime * rent * 12 / 365


def exposure_adj(cfg: Config, share: float, cap: float) -> float:
    ec = cfg.section("expirations")
    gap_pts = (share - cap) * 100
    if gap_pts > 0:
        return min(ec["over_cap_max_pct"], ec["over_cap_pct_per_point"] * gap_pts)
    return -min(ec["under_cap_max_pct"], ec["under_cap_pct_per_point"] * -gap_pts)


def price_terms(cfg: Config, rent12: float, move_in: date, profile: dict, caps: dict, season: dict,
                terms: list[int] | None = None, ready_date: date | None = None, renewal_rate: float | None = None,
                rounding=5, floor: float | None = None, exposure_scale: float = 1.0) -> list[dict]:
    """Price each term for a lease starting ``move_in``. ``floor`` (renewals) is the lowest rent allowed."""
    ec = cfg.section("expirations")
    terms = terms or ec["term_options"]
    std = ec["standard_term"]
    r = ec["renewal_rate"] if renewal_rate is None else renewal_rate
    total = profile["total_units"]

    def turn_per_month(t):
        end = lease_end(move_in, t)
        return (1 - r) * turnover_cost(cfg, rent12, end, season) / t

    base_turn = turn_per_month(std)
    delay_days = 0
    if ready_date is not None:
        delay_days = max(0, (move_in - ready_date).days - ec["move_in_grace_days"])
    rows = []
    for t in terms:
        end = lease_end(move_in, t)
        em = end.month
        share_after, cap = window_share_cap(cfg, profile["counts"], caps, total, em, extra=1)
        turn = (turn_per_month(t) - base_turn) / rent12
        expo = exposure_adj(cfg, share_after, cap)
        if expo > 0:
            expo *= exposure_scale
        lock = 0.0
        step = 0.0
        if t > std:
            lock = ec["market_growth_pct"] * (t - std) / t
            if ec.get("step_up_enabled"):
                step = ec["step_up_pct"]
                lock = max(0.0, lock - step * (t - std) / t)
        delay = 0.0
        if delay_days:
            delay = min(ec["move_in_delay_max_pct"], ec["move_in_delay_share"] * (delay_days * 12 / 365) / t)
        adj = turn + expo + lock + delay
        adj = _clip(adj, ec["term_adj_min_pct"], ec["term_adj_max_pct"])
        rent = rent12 * (1 + adj)
        notes = []
        if share_after > cap:
            notes.append(f"{end:%b} over cap ({share_after:.0%} vs {cap:.0%})")
        elif expo < 0:
            notes.append(f"{end:%b} has room ({share_after:.0%} vs {cap:.0%})")
        if delay_days:
            notes.append(f"{delay_days} days past ready")
        rows.append({"term_months": t, "move_in": move_in.isoformat(), "lease_end": end.isoformat(),
                     "expires_month": f"{end:%Y-%m}", "expiring_share_after": round(share_after, 3),
                     "cap": round(cap, 3), "turnover_pct": round(turn, 4), "exposure_pct": round(expo, 4),
                     "lock_in_pct": round(lock, 4), "move_in_delay_pct": round(delay, 4),
                     "premium_pct": round(adj, 4), "rent": rent,
                     "year2_rent": rent * (1 + step) if step else None, "notes": "; ".join(notes)})
    r12 = next((x["rent"] for x in rows if x["term_months"] == std), rent12)
    for x in rows:
        if ec.get("shorter_never_cheaper", True) and x["term_months"] < std and x["rent"] < r12:
            x["rent"] = r12
            x["notes"] = "; ".join(filter(None, [x["notes"], "held at 12-month rent"]))
        if floor is not None and x["rent"] < floor:
            x["rent"] = floor
            x["notes"] = "; ".join(filter(None, [x["notes"], "held at renewal floor"]))
        x["rent"] = _shown(x["rent"], rounding)
        if x["year2_rent"]:
            x["year2_rent"] = _shown(x["year2_rent"], rounding)
        x["promote"] = False
    best = min(rows, key=lambda x: (x["rent"], abs(x["term_months"] - std)))
    best["promote"] = True
    return rows


def _shown(x: float, rounding) -> float:
    """``rounding``: a step in dollars, or a function giving the rent to show (see presentation.py)."""
    if callable(rounding):
        return rounding(x)
    return round(x / rounding) * rounding if rounding else round(x, 2)


def move_in_dates(cfg: Config, today: date, ready: date | None) -> list[date]:
    ec = cfg.section("expirations")
    start = max(today, ready or today)
    return [start + timedelta(days=o) for o in ec["move_in_offsets_days"]]


def profile_rows(profile: dict, caps: dict, season: dict, cfg: Config | None = None) -> list[dict]:
    rows = [{"month": MONTH_KEYS[m - 1].title(), "signed": round(profile["signed"].get(m, 0), 2),
             "pending": round(profile["pending"].get(m, 0), 2), "projected_leaseup": round(profile["projected"].get(m, 0), 2),
             "month_to_month_spread": round(profile["month_to_month"] / 12, 2),
             "total": round(profile["counts"][m], 2), "share": round(profile["share"][m], 3), "cap": round(caps[m], 3),
             "over_cap": profile["share"][m] > caps[m] + 1e-9, "demand_index": round(season["index"][m], 3)}
            for m in range(1, 13)]
    if cfg is not None and int(cfg.section("expirations").get("cap_window_months", 1)) > 1:
        total = profile["total_units"]
        for r, m in zip(rows, range(1, 13)):
            ws, wc = window_share_cap(cfg, profile["counts"], caps, total, m)
            r.update(window_share=round(ws, 3), window_cap=round(wc, 3), over_cap=ws > wc + 1e-9)
    return rows


def exposure_scale(cfg: Config, stage: str, leased_share: float) -> float:
    if stage == "lease_up":
        return 1.0
    pts = cfg.section("expirations").get("over_cap_scale_curve")
    if not pts:
        return 1.0
    if leased_share <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if leased_share <= x1:
            return y0 + (y1 - y0) * (leased_share - x0) / (x1 - x0)
    return pts[-1][1]
