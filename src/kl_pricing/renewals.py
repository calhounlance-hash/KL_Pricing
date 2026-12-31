"""Renewal offers (LC 2026-12-18).

Each week, leases ending ``offer_lead_days`` out get an offer; the rest of the pipeline is shown
so the site team sees what's coming. For each lease:

1. Market: the floor plan's recommended 12-month new-lease effective rent, moved for the season
   the renewal starts in, minus any charges the market figure includes that lease rent doesn't
   (``market_fee_basis_usd``).
2. Bounds: never below current rent (or a minimum increase) when ``never_reduce``; at most
   ``max_increase_pct`` / ``max_increase_usd``; rent plus planned changes in other monthly charges
   (pest, trash, internet) within ``max_total_increase_pct`` of what the resident pays now; minimum
   increase only when the resident is already at or above ``above_market_hold_pct`` of market.
3. Choice: the increase with the highest expected 12-month revenue, where a resident who leaves is
   replaced at market after a turnover (make-ready, leasing, vacant days for that season), and the
   chance of renewing falls with the size of the increase and with rent above market. A budgeted
   retention goal is honored when any allowed increase meets it.
4. Terms: the same term grid as new leases (expiration caps, turnover, lock-in), never below the floor,
   plus a month-to-month rate.
"""
from __future__ import annotations

from datetime import date, timedelta

from .config import Config
from .presentation import present_rent
from .expirations import price_terms


def _d(s):
    return date.fromisoformat(s) if s else None


def renewal_prob(rc: dict, inc: float, new_rent: float, market: float | None) -> float:
    p = rc["base_renewal_prob"] - rc["prob_drop_per_pct"] * inc * 100
    if market:
        p -= min(rc["max_above_market_drop"], rc["prob_drop_above_market_per_pct"] * max(0.0, (new_rent / market - 1) * 100))
    return max(0.05, min(0.95, p))


def choose_increase(cfg: Config, rent: float, other: float, market: float | None, end: date,
                    season: dict, replacement: float | None = None) -> dict:
    from .expirations import turnover_cost
    rc = cfg.section("renewals")
    lo = rc["min_increase_pct"] if rc["never_reduce"] else -0.05
    hi = min(rc["max_increase_pct"], rc["max_increase_usd"] / rent)
    notes = []
    if rc.get("include_other_charges", True):
        cap_total = (rc["max_total_increase_pct"] * (rent + other) - rc["charge_changes_usd"]) / rent
        if cap_total < hi:
            hi = cap_total
            notes.append("limited by total increase incl. other charges")
    if market and rent >= rc["above_market_hold_pct"] * market:
        hi = lo
        notes.append(f"already {rent / market:.0%} of market: minimum increase")
    hi = max(hi, lo)
    if not rc["never_reduce"] and market and rent > market:
        lo = max(lo, market / rent - 1)
    step = rc["step_pct"]
    grid = []
    i = lo
    while i <= hi + 1e-9:
        grid.append(round(i, 4))
        i += step
    if grid[-1] < hi - 1e-9:
        grid.append(round(hi, 4))
    repl = replacement or market or rent
    tc = turnover_cost(cfg, repl, end, season)
    best = None
    for inc in grid:
        new = rent * (1 + inc)
        p = renewal_prob(rc, inc, new, market)
        ev = p * 12 * new + (1 - p) * (12 * repl - tc)
        cand = {"increase_pct": inc, "rent": new, "retention": p, "ev": ev}
        if rc.get("retention_goal") and p < rc["retention_goal"]:
            cand["below_goal"] = True
        key = (not cand.get("below_goal", False), ev)
        if best is None or key > best[0]:
            best = (key, cand)
    c = best[1]
    if c.get("below_goal"):
        notes.append(f"no allowed increase meets the {rc['retention_goal']:.0%} retention goal")
    elif rc.get("retention_goal") and any(renewal_prob(rc, g, rent * (1 + g), market) < rc["retention_goal"] for g in grid):
        notes.append(f"held to the {rc['retention_goal']:.0%} retention goal")
    c["turnover_cost"] = tc
    c["notes"] = notes
    return c


def renewal_offers(cfg: Config, leases: list[dict], plan_rents: dict[str, float], profile: dict, caps: dict,
                   season: dict, today: date, plan_new_lease: dict[str, float] | None = None,
                   exposure_scale: float = 1.0, base_plans: set[str] | frozenset = frozenset()) -> list[dict]:
    """plan_rents: leveled comp market rent per plan (what the resident could rent elsewhere).
    plan_new_lease: our recommended 12-month new-lease effective rent (what we re-lease at if they leave).
    base_plans: plans whose rents above are already base rent, so ``market_fee_basis_usd`` is not taken off again."""
    rc = cfg.section("renewals")
    ec = cfg.section("expirations")
    sc = cfg.section("seasonality")
    rounding = cfg.section("guardrails").get("rounding", 5)
    horizon = today + timedelta(days=rc["pipeline_days"])
    renewed_units = {str(l.get("unit_id")) for l in leases if l["status_id"] == 3}
    rows = []
    idx_now = sum(season["index"][(today + timedelta(days=k)).month] for k in range(30)) / 30
    for l in leases:
        if l["status_id"] != 4 or not l.get("rent"):
            continue
        end = _d(l.get("lease_end"))
        mtm = l.get("is_month_to_month") in (1, "1", True)
        if str(l.get("unit_id")) in renewed_units:
            continue  # already renewed (future lease on file)
        if not mtm and (not end or end > horizon):
            continue
        if mtm or end < today:
            end = today + timedelta(days=rc["offer_lead_days"])  # can be offered now with notice
        start = end + timedelta(days=1)
        rent = float(l["rent"])
        other = float(l.get("other_monthly_charges") or 0)
        plan = l.get("floorplan")
        market = plan_rents.get(plan)
        proxy = not market
        basis = 0.0 if plan in base_plans and not proxy else rc["market_fee_basis_usd"]
        if proxy:  # plan not priced (e.g. off the marketing feed): assume market is current rent plus expected growth
            market = (rent + basis) * (1 + ec["market_growth_pct"])
        if market:
            # Season the renewal starts in vs the season today's new-lease rent was set for.
            idx_start = season["index"][start.month]
            sea = max(-sc["max_pricing_adj_pct"], min(sc["max_pricing_adj_pct"], sc["pricing_sensitivity"] * (idx_start - idx_now)))
            market = market * (1 + sea) - basis
        repl = (plan_new_lease or {}).get(plan)
        if repl:
            repl -= basis
        c = choose_increase(cfg, rent, other, market, end, season, replacement=repl)
        floor = rent * (1 + (rc["min_increase_pct"] if rc["never_reduce"] else -1))
        prof = {**profile, "counts": dict(profile["counts"])}
        if not mtm and l.get("lease_end") and _d(l["lease_end"]) >= today:
            prof["counts"][end.month] = max(0.0, prof["counts"][end.month] - 1)  # this lease is the one renewing
        pc = cfg.section("presentation")
        shown = rounding
        if pc.get("enabled"):
            fl = floor if rc["never_reduce"] else None
            shown = lambda x, _r=rent, _f=fl: present_rent(x, _r, pc, renewal=True, floor=_f).price
        grid = price_terms(cfg, c["rent"], start, prof, caps, season, terms=rc["term_options"],
                           renewal_rate=c["retention"], rounding=shown, exposure_scale=exposure_scale, floor=floor if rc["never_reduce"] else None)
        r12 = next((g["rent"] for g in grid if g["term_months"] == ec["standard_term"]), round(c["rent"]))
        offer_by = end - timedelta(days=rc["offer_lead_days"])
        row = {
            "unit_number": l.get("unit_number"), "floorplan": plan, "lease_end": l.get("lease_end"),
            "month_to_month": mtm, "offer_by": offer_by.isoformat(),
            "batch": "overdue" if offer_by < today else "this week" if offer_by <= today + timedelta(days=7) else f"week of {offer_by - timedelta(days=offer_by.weekday()):%Y-%m-%d}",
            "unit_id": l.get("unit_id"), "current_rent": rent, "other_charges": other, "market_rent": round(market, 2) if market else None,
            "new_lease_effective": round(repl, 2) if repl else None,
            "gap_to_market_pct": round(rent / market - 1, 4) if market else None,
            "rec_increase_pct": round(r12 / rent - 1, 4), "rec_rent_12": r12,
            "expected_retention": round(c["retention"], 3), "turnover_cost": round(c["turnover_cost"]),
            "month_to_month_rent": (present_rent(r12 * (1 + rc["month_to_month_premium_pct"]), None, pc).price
                                    if pc.get("enabled") else
                                    round(r12 * (1 + rc["month_to_month_premium_pct"]) / rounding) * rounding),
        }
        for g in grid:
            row[f"rent_{g['term_months']}"] = g["rent"]
        row["promote_term"] = next(g["term_months"] for g in grid if g["promote"])
        row["notes"] = "; ".join(c["notes"] + (["plan not priced: market assumed = current rent + expected growth"] if proxy else []))
        rows.append(row)
    rows.sort(key=lambda r: (r["offer_by"], str(r["unit_number"])))
    return rows
