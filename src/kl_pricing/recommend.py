"""Baseline recommender: comp-based rent per floor plan, adjusted for demand.

    target effective rent = market rent (comps)
                            x (1 + positioning premium)
                            x (1 + demand adjustment)   # lease-up pace, or forward exposure once stabilized
                            x (1 + days-on-market adjustment)
                            bounded to [floor, ceiling] x market

The target effective rent is then delivered through two separate levers, base
rent and a concession (weeks free), according to ``concessions.mode`` and the
per-run guardrails. Lease expirations shape the lease-term price grid.

Every parameter comes from config/defaults.toml and the property's TOML file.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median

from .comps import MarketRent, collect_comps, market_rent_for
from .config import Config
from . import expirations as xp
from .renewals import renewal_offers
from . import amenities as am
from .advertised import ad_check, is_loss_leader, is_marketed, leader_rows
from .entrata import unit_base_rent, unit_fees
from .fees import subject_fee_total, subject_leveling
from .leader import suggest as suggest_leader
from .presentation import present_concession, present_rent
from .specials import current_special, lease_check_flags, recent_concessions

LEASED_STATUSES = {3, 4, 5}  # Future, Current, Notice


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, 1)


def _round_to(x: float, step: float) -> float:
    return round(x / step) * step if step else x


@dataclass
class PlanRecommendation:
    floorplan: str
    units: int
    leased_units: int
    available_units: int
    market: MarketRent
    current_base: float | None
    current_concession_weeks: float
    current_effective: float | None
    demand_adj_pct: float
    dom_adj_pct: float
    target_effective: float | None
    recommended_base: float | None
    recommended_concession_weeks: float
    recommended_effective: float | None
    term_grid: list[dict]
    drivers: list[str] = field(default_factory=list)
    signals: dict = field(default_factory=dict)
    # Required monthly fees Entrata's quoted rent includes. Every rent above is base rent, before these.
    fees_in_rent: float = 0.0
    loss_leaders: list[str] = field(default_factory=list)

    def row(self) -> dict:
        return {
            "floorplan": self.floorplan, "units": self.units, "leased_units": self.leased_units,
            "available_units": self.available_units,
            "market_rent": _r(self.market.market_rent), "comp_rent": _r(self.market.comp_rent),
            "avm_rent": self.market.avm_rent, "comps_used": self.market.comps_used,
            "current_base": self.current_base, "current_concession_weeks": self.current_concession_weeks,
            "current_effective": _r(self.current_effective),
            "demand_adj_pct": round(self.demand_adj_pct, 4), "dom_adj_pct": round(self.dom_adj_pct, 4),
            "target_effective": _r(self.target_effective),
            "recommended_base": self.recommended_base,
            "recommended_concession_weeks": self.recommended_concession_weeks,
            "recommended_effective": _r(self.recommended_effective),
            "required_fees_in_rent": self.fees_in_rent,
            "current_total": _r(self.current_base + self.fees_in_rent) if self.current_base else None,
            "recommended_total": _r(self.recommended_base + self.fees_in_rent) if self.recommended_base else None,
            "loss_leader_units": "; ".join(self.loss_leaders),
        }


def _r(x):
    return round(x, 2) if x is not None else None


def effective_rent(base: float, weeks_free: float, term_months: int) -> float:
    term_weeks = term_months * 52 / 12
    return base * (1 - weeks_free / term_weeks)


# Signals ----------------------------------------------------------------------

def leased_units_by_plan(leases: list[dict]) -> dict[str, set]:
    out: dict[str, set] = defaultdict(set)
    for l in leases:
        if l["status_id"] in LEASED_STATUSES and l.get("unit_id"):
            out[l.get("floorplan") or "?"].add(str(l["unit_id"]))
    return out


def lease_pace(leases: list[dict], plans: list[str], unleased_by_plan: dict[str, int], today: date,
               window_days: int, applicant_weight: float) -> dict[str, dict]:
    """Signed leases and pending applications in the window, per plan.

    Applications without a unit or floor plan are spread across plans by their
    share of unleased units. Several applications on one unit count once.
    """
    start = today - timedelta(days=window_days)
    signed: dict[str, set] = defaultdict(set)
    apps: dict[str, set] = defaultdict(set)
    unassigned = 0
    for l in leases:
        if l["status_id"] in LEASED_STATUSES | {6}:
            d = _d(l.get("signed_date")) or _d(l.get("lease_start"))
            if d and start < d <= today and l.get("unit_id"):
                signed[l.get("floorplan") or "?"].add(str(l["unit_id"]))
        elif l["status_id"] == 1:
            d = _d(l.get("application_date"))
            if d and start < d <= today:
                if l.get("floorplan") and l.get("unit_id"):
                    apps[l["floorplan"]].add(str(l["unit_id"]))
                elif l.get("floorplan"):
                    apps[l["floorplan"]].add(f"lease:{l['lease_id']}")
                else:
                    unassigned += 1
    total_unleased = sum(unleased_by_plan.values()) or 1
    out = {}
    for p in plans:
        share = unleased_by_plan.get(p, 0) / total_unleased
        n_apps = len(apps[p]) + unassigned * share
        out[p] = {"signed": len(signed[p]), "applications": round(n_apps, 2),
                  "pace": len(signed[p]) + applicant_weight * n_apps, "unleased_share": share}
    return out


def days_on_market(unit: dict, today: date) -> int | None:
    d = _d(unit.get("available_date"))
    if d is None or d > today:
        return None
    return (today - d).days


def dom_adjustment(dom: float | None, dc: dict) -> float:
    if dom is None:
        return 0.0
    over = dom - dc["dom_grace_days"]
    if over <= 0:
        return 0.0
    steps = math.ceil(over / dc["dom_step_days"])
    return -min(dc["dom_max_pct"], steps * dc["dom_step_pct"])


def expiration_counts(leases: list[dict], applicant_weight: float) -> Counter:
    c: Counter = Counter()
    for l in leases:
        end = _d(l.get("lease_end"))
        if not end:
            continue
        if l["status_id"] in LEASED_STATUSES:
            c[(end.year, end.month)] += 1
        elif l["status_id"] == 1:
            c[(end.year, end.month)] += applicant_weight
    return c


# Main ---------------------------------------------------------------------------

def recommend(cfg: Config, units: list[dict], leases: list[dict], specials: list[dict], rentcast: dict,
              today: date, leads: list[dict] | None = None, lead_events: list[dict] | None = None,
              charges: list[dict] | None = None, ads: list[dict] | None = None, ads_date: str | None = None) -> dict:
    cc, pc, dc, lc, ec, kc, gc = (cfg.section(s) for s in
                                  ("comps", "positioning", "demand", "leaseup", "expirations", "concessions", "guardrails"))
    total_units = int(cfg.prop.get("total_units") or len(units))
    term = ec["standard_term"]
    term_weeks = term * 52 / 12

    comps, _ = collect_comps(rentcast)
    compset_info: dict = {}
    subject: dict | None = None
    if cfg.section("compset").get("enabled", False):
        from .compset import compset_streets, survey_comps
        surveyed, compset_info = survey_comps(cfg, today)
        if surveyed:
            streets = compset_streets(compset_info["comp_set"])
            comps = [c for c in comps if c.address.split(",")[0].strip().lower() not in streets] + surveyed
        subject = {**cfg.section("subject_features"), "_values": cfg.section("adjustments")}
        sf = subject_leveling(cfg)
        if sf:
            subject["_fees"] = sf
    else:
        sf = None
    leased = leased_units_by_plan(leases)
    leased_ids = set().union(*leased.values()) if leased else set()
    leased_share = len(leased_ids) / max(total_units, 1)
    stage = cfg.prop.get("stage", "auto")
    if stage == "auto":
        stage = "lease_up" if leased_share < lc["stabilized_threshold"] else "stabilized"

    units_by_plan: dict[str, list[dict]] = defaultdict(list)
    for u in units:
        units_by_plan[u["floorplan"]].append(u)
    plans = [p for p in cfg.floorplans if p in units_by_plan] or list(units_by_plan)
    unleased = {p: sum(1 for u in units_by_plan[p] if str(u["unit_id"]) not in leased_ids) for p in plans}
    pace = lease_pace(leases, plans, unleased, today, lc["pace_window_days"], lc["applicant_weight"])

    special = current_special(specials, today)
    current_weeks = special["weeks_free"]
    # A special that needs a longer lease is spread over that lease, not over 12 months.
    special_term = max(term, (special["special"] or {}).get("lease_term_months") or term)
    given = recent_concessions(leases, today)
    special_flags = special["flags"] + lease_check_flags(current_weeks, given)
    expirations = expiration_counts(leases, lc["applicant_weight"])
    season = xp.seasonal_index(cfg, leads, today)
    season_adj, season_idx = xp.seasonal_price_adj(cfg, season, today)
    vac = xp.vacancy_cost(cfg, leases, today)
    caps = xp.monthly_caps(cfg, season, vac)
    profile = xp.expiration_profile(cfg, leases, units, today, stage)
    xscale = xp.exposure_scale(cfg, stage, leased_share)

    con_adj, con_note, con_info = construction_position(cfg, units, today)

    fun = None
    if cfg.section("funnel").get("enabled", False):
        from .funnel import funnel_signals
        fun = funnel_signals(cfg, units, leases, leads, lead_events, plans, stage, leased, season, today)

    # Concession ceiling follows occupancy the same way price position does.
    kc = dict(kc)
    kc["max_weeks"], weeks_note = concession_cap(stage, leased_share, cfg)

    prc = cfg.section("presentation")
    ac = cfg.section("amenity_premiums")
    reg = am.load_registry(cfg.key) if ac.get("enabled") else {"premiums": {}, "units": {}, "match": {}}

    low_units: list[dict] = []
    results: list[PlanRecommendation] = []
    unit_rows: list[dict] = []
    for p in plans:
        fp = cfg.floorplans.get(p)
        plan_units = units_by_plan[p]
        subj_p = subject
        if subject is not None and fp.garage_cars is not None:
            subj_p = {**subject, "garage_cars": fp.garage_cars}
        known = [f for u in plan_units if (f := unit_fees(u)) is not None]
        fees_in_rent = median(known) if known else 0.0
        if subject is not None and known:
            subj_p = {**subj_p, "_fees_in_rent": fees_in_rent, "_fee_total": subject_fee_total(cfg, fees_in_rent, sf)}
        mr = market_rent_for(fp, comps, (rentcast.get("avm") or {}).get(p), cfg, today, subj_p)
        # Current asking rent: from units being marketed (vacant or on notice) when there are any,
        # since occupied units' list rents can be stale; otherwise from every unit of the plan.
        # Units Entrata tags as loss leaders never set the plan's rent.
        leaders = [u for u in plan_units if is_loss_leader(u, cfg)]
        regular = [u for u in plan_units if not is_loss_leader(u, cfg)]
        pools = [("", [u for u in regular if is_marketed(u)]),
                 ("Only loss leaders are open, so today's rent comes from the plan's other units", regular),
                 ("Every unit in the plan is a loss leader, so today's rent is a loss-leader rent", leaders)]
        asks, ask_note = next(((a, n) for n, us in pools if (a := [b for u in us if (b := unit_base_rent(u))])), ([], ""))
        cur_base = median(asks) if asks else None
        cur_eff = effective_rent(cur_base, current_weeks, special_term) if cur_base else None
        ll_rows = leader_rows(cfg, p, plan_units, cur_base)
        low_units.extend(ll_rows)
        open_leaders = [r["unit_number"] for r in ll_rows if r["tagged"]]
        drivers: list[str] = []
        if open_leaders:
            drivers.append(f"Loss leaders left out of today's rent (tagged in Entrata): {', '.join(open_leaders)}")
        if ask_note and any(is_marketed(u) for u in leaders):
            drivers.append(ask_note)
        signals: dict = {"stage": stage}

        # demand ---------------------------------------------------------------
        fp_sig = fun["plans"].get(p) if fun else None
        pace_applied = 0.0
        if stage == "lease_up" and fp_sig:
            demand = fp_sig["adj_pct"]
            pace_applied = demand
            signals.update(funnel=fp_sig)
            drivers.append(_pace_driver(fp_sig, demand))
        elif stage == "lease_up":
            pinfo = pace[p]
            target = lc["target_leases_per_month"] * lc["pace_window_days"] / 30.44 * pinfo["unleased_share"]
            ratio = pinfo["pace"] / target if target else 1.0
            demand = _clip(lc["pace_sensitivity"] * (ratio - 1), -lc["max_adjust_pct"], lc["max_adjust_pct"])
            signals.update(pace=round(pinfo["pace"], 2), pace_target=round(target, 2), pace_ratio=round(ratio, 2),
                           signed_in_window=pinfo["signed"], applications_in_window=pinfo["applications"])
            drivers.append(f"Lease-up pace {pinfo['pace']:.1f} vs target {target:.1f} in the last "
                           f"{lc['pace_window_days']} days ({pinfo['signed']} signed, {pinfo['applications']:.1f} "
                           f"applications) -> {demand:+.1%}")
        else:
            horizon = today + timedelta(days=dc["exposure_horizon_days"])
            notice_ids = {str(l["unit_id"]) for l in leases if l["status_id"] == 5 and l.get("unit_id")
                          and (_d(l.get("lease_end")) or horizon) <= horizon}
            preleased = {str(l["unit_id"]) for l in leases if l["status_id"] == 3 and l.get("unit_id")}
            vacant = {str(u["unit_id"]) for u in plan_units if str(u["unit_id"]) not in leased.get(p, set())}
            exposed = (vacant | notice_ids & {str(u["unit_id"]) for u in plan_units}) - preleased
            exposure = len(exposed) / max(len(plan_units), 1)
            demand = _clip(-dc["exposure_sensitivity"] * (exposure - dc["target_exposure_pct"]),
                           -dc["max_adjust_pct"], dc["max_adjust_pct"])
            signals.update(exposure=round(exposure, 3), exposure_target=dc["target_exposure_pct"])
            drivers.append(f"{dc['exposure_horizon_days']}-day exposure {exposure:.0%} vs target "
                           f"{dc['target_exposure_pct']:.0%} -> {demand:+.1%}")
            if fp_sig:
                cap = cfg.section("funnel")["combined_max_pct"]
                pace_adj = _clip(demand + fp_sig["adj_pct"], -cap, cap) - demand
                demand += pace_adj
                pace_applied = pace_adj
                signals.update(funnel=fp_sig)
                drivers.append(_pace_driver(fp_sig, pace_adj))

        # days on market -------------------------------------------------------
        avail = [u for u in plan_units if str(u["unit_id"]) not in leased_ids]
        doms = [d for u in avail if (d := days_on_market(u, today)) is not None]
        plan_dom = median(doms) if doms else None
        dom_adj = dom_adjustment(plan_dom, dc)
        signals.update(median_days_on_market=plan_dom, units_on_market=len(doms))
        if plan_dom is not None:
            drivers.append(f"Median {plan_dom:.0f} days on market across {len(doms)} ready units -> {dom_adj:+.1%}")

        # target ---------------------------------------------------------------
        premium = fp.target_premium_pct if fp.target_premium_pct is not None else pc["target_premium_pct"]
        occ_adj, occ_note = occupancy_position(stage, leased_share, cfg)
        signals["occupancy_position_pct"] = round(occ_adj, 4)
        drivers.append(f"{occ_note} -> {occ_adj:+.1%}")
        if con_adj:
            ccap = cfg.section("construction").get("max_combined_discount_pct", 1.0)
            if occ_adj + con_adj < -ccap:
                con_adj_p = min(0.0, -ccap - occ_adj)
                drivers.append(f"{con_note} -> {con_adj_p:+.1%} (limited so lease-up plus construction "
                               f"discounts stay within {ccap:.0%})")
            else:
                con_adj_p = con_adj
                drivers.append(f"{con_note} -> {con_adj_p:+.1%}")
            occ_adj_total = occ_adj + con_adj_p
            signals["construction_position_pct"] = round(con_adj_p, 4)
        else:
            occ_adj_total = occ_adj
        target_eff = None
        if mr.market_rent:
            target_eff = (mr.market_rent * (1 + premium) * (1 + occ_adj_total) * (1 + demand) * (1 + dom_adj)
                          * (1 + season_adj))
            if season_adj:
                drivers.append(f"Seasonal demand index {season_idx:.2f} for move-ins in the next "
                               f"{cfg.section('seasonality')['forward_window_days']} days -> {season_adj:+.1%}")
            lo, hi = gc["floor_pct_of_market"] * mr.market_rent, gc["ceiling_pct_of_market"] * mr.market_rent
            if not lo <= target_eff <= hi:
                drivers.append("Target held inside the floor/ceiling band around market rent")
            target_eff = _clip(target_eff, lo, hi)
            if cur_eff:
                step_lo = cur_eff * (1 - gc["max_effective_decrease_pct_per_run"])
                step_hi = cur_eff * (1 + gc["max_effective_increase_pct_per_run"])
                if not step_lo <= target_eff <= step_hi:
                    drivers.append(f"Model target ${target_eff:,.0f} is more than one run's step from current "
                                   f"effective ${cur_eff:,.0f}; moving part way")
                    signals["model_target_effective"] = round(target_eff, 2)
                target_eff = _clip(target_eff, step_lo, step_hi)
            if mr.survey_rent and mr.compset_share >= 1.0:
                drivers.insert(0, f"Comp market rent ${mr.market_rent:,.0f}: tracked comp set only "
                                  f"(${mr.survey_rent:,.0f} from {mr.survey_comps} leveled plans; no RentCast data)")
            elif mr.survey_rent and mr.compset_share:
                drivers.insert(0, f"Comp market rent ${mr.market_rent:,.0f}: {mr.compset_share:.0%} tracked comp set "
                                  f"(${mr.survey_rent:,.0f} from {mr.survey_comps} leveled plans) + "
                                  f"{1 - mr.compset_share:.0%} RentCast homes (median ${mr.comp_rent or 0:,.0f}, "
                                  f"AVM ${mr.avm_rent or 0:,.0f})")
            else:
                drivers.insert(0, f"Comp market rent ${mr.market_rent:,.0f} ({mr.comps_used} comps"
                                  f"{', widened to adjacent bedroom counts' if mr.widened else ''}; "
                                  f"comp median ${mr.comp_rent or 0:,.0f}, RentCast AVM ${mr.avm_rent or 0:,.0f})")
            if premium:
                drivers.insert(1, f"Positioning premium {premium:+.1%}")

        # levers ---------------------------------------------------------------
        rec_base, rec_weeks = cur_base, current_weeks
        kc_plan = kc
        if kc.get("cap_burns_off_gradually", True) and current_weeks and current_weeks > kc["max_weeks"]:
            # A special already above the occupancy cap is burned off only as fast as the
            # effective-rent step allows: the cap never forces a jump in effective rent.
            abs_max = cfg.section("concessions")["max_weeks"]
            kc_plan = dict(kc, max_weeks=min(current_weeks, abs_max))
            drivers.append(f"Current special ({current_weeks:g} weeks) is above the {kc['max_weeks']:.1f}-week cap; "
                           f"it is reduced only as fast as the effective-rent step allows")
        if target_eff and cur_base:
            rec_base, rec_weeks = split_levers(cur_base, current_weeks, target_eff, term, kc_plan, gc, mr.market_rent)
            if rec_base != cur_base:
                if prc.get("enabled"):
                    raw_base = rec_base
                    pres = present_rent(rec_base, cur_base, prc)
                    rec_base = pres.price
                    if pres.note:
                        drivers.append(f"Price shown: {pres.note}")
                    if kc["enabled"] and abs(rec_base - raw_base) >= 1 and rec_base > 0:
                        # Re-solve weeks free so the shown base still lands on the target.
                        w = (1 - target_eff / rec_base) * term_weeks
                        w = math.floor(_clip(w, 0.0, kc_plan["max_weeks"]) * 2 + 1e-9) / 2
                        rec_weeks = 0.0 if w < kc_plan["min_weeks"] else w
                else:
                    rec_base = _round_to(rec_base, gc["rounding"])
        elif target_eff and not cur_base:
            # No asking rent in Entrata yet (vacant, rehab or newly loaded plan): the first
            # price is the model target itself, with no special and no per-run step limit.
            rec_weeks = 0.0
            rec_base = (present_rent(target_eff, None, prc).price if prc.get("enabled")
                        else _round_to(target_eff, gc["rounding"]))
            drivers.append(f"No current asking rent in Entrata; opening price set at the model target "
                           f"(${rec_base:,.0f}, no special)")
        rec_eff = effective_rent(rec_base, rec_weeks, term) if rec_base else None
        drivers.append(weeks_note)
        if rec_eff and target_eff and abs(rec_eff - target_eff) / target_eff > 0.02:
            drivers.append(f"Base-rent guardrails and half-week concession steps leave effective rent "
                           f"${rec_eff:,.0f} vs step target ${target_eff:,.0f}")

        grid = []
        if rec_base:
            readies = [d for u in avail if (d := _d(u.get("available_date")))]
            ready = max(today, min(readies)) if readies else today
            for mi in xp.move_in_dates(cfg, today, ready):
                shown = (lambda x, _c=rec_base: present_rent(x, _c, prc).price) if prc.get("enabled") else gc["rounding"]
                for g in xp.price_terms(cfg, rec_base, mi, profile, caps, season, ready_date=ready,
                                        rounding=shown, exposure_scale=xscale):
                    g["effective"] = round(effective_rent(g["rent"], rec_weeks, g["term_months"]) if g["term_months"] >= term
                                           else g["rent"], 2)
                    grid.append(g)

        unit_prem: dict[str, float] = {}
        for u in avail:
            prem, parts = am.unit_premium(reg, u, ac.get("apply_statuses", ["approved"]))
            pprem, pparts = am.unit_premium(reg, u, ac.get("show_statuses", ["proposed"]))
            unit_prem[str(u["unit_number"])] = prem + pprem
            ucur = unit_base_rent(u)
            leader = is_loss_leader(u, cfg)
            u_base = rec_base
            if rec_base and prem:
                u_base = present_rent(rec_base + prem, ucur, prc).price if prc.get("enabled") else _round_to(rec_base + prem, gc["rounding"])
            u_prop = None
            if rec_base and pprem:
                u_prop = present_rent(rec_base + prem + pprem, ucur, prc).price if prc.get("enabled") else _round_to(rec_base + prem + pprem, gc["rounding"])
            if leader and ucur:   # hold the leader's own price; never above the rest of the plan
                u_base, u_prop = (min(ucur, rec_base) if rec_base else ucur), None
            udom = days_on_market(u, today)
            extra = dom_adjustment(udom, dc) - dom_adj
            adj_bldg = str(u.get("building")) in {str(b) for b in con_info.get("adjacent_buildings", [])}
            if adj_bldg:
                extra -= con_info.get("adjacent_extra_pct", 0.0)
            extra_weeks = round(max(0.0, -extra) * term_weeks * 2) / 2
            unit_rows.append({
                "unit_number": u["unit_number"], "floorplan": p, "status": u["status"],
                "available_date": u["available_date"], "days_on_market": udom,
                "current_rent": ucur,
                "recommended_base": u_base,
                "plan_base": rec_base,
                "amenity_premium": prem, "premiums": "; ".join(parts),
                "proposed_premium": pprem, "proposed_premiums": "; ".join(pparts),
                "base_with_proposed": u_prop,
                "recommended_concession_weeks": (0 if not kc["enabled"] else rec_weeks if leader
                                                 else min(kc["max_weeks"], rec_weeks + extra_weeks)),
                "aged_unit_extra_weeks": 0.0 if leader else extra_weeks,
                "next_to_construction": adj_bldg,
                "loss_leader": leader,
            })

        if prc.get("enabled") and rec_weeks and rec_base:
            signals["concession_display"] = present_concession(rec_weeks, rec_base, prc)
        ll = suggest_leader(cfg, p, fp_sig, avail, today, rec_base, cur_base, pace_applied, unit_prem, ll_rows)
        if ll:
            signals["loss_leader"] = ll
            if ll.get("suggested"):
                drivers.append("Loss-leader option: " + ll["reason"])

        results.append(PlanRecommendation(
            floorplan=p, units=len(plan_units), leased_units=len(leased.get(p, set())), available_units=len(avail),
            market=mr, current_base=cur_base, current_concession_weeks=current_weeks, current_effective=cur_eff,
            demand_adj_pct=demand, dom_adj_pct=dom_adj, target_effective=target_eff,
            recommended_base=rec_base, recommended_concession_weeks=rec_weeks, recommended_effective=rec_eff,
            term_grid=grid, drivers=drivers, signals=signals, fees_in_rent=fees_in_rent, loss_leaders=open_leaders))

    base_plans = {p for p in plans if any(unit_fees(u) is not None for u in units_by_plan[p])}
    return {
        "property": cfg.prop.get("name"), "as_of": today.isoformat(), "stage": stage,
        "leased_units": len(leased_ids), "total_units": total_units, "leased_share": round(leased_share, 3),
        "current_specials": [s for s in specials if s["active"]],
        "special_check": {"special": special["special"], "weeks_free": current_weeks, "recent_leases": given,
                          "flags": special_flags},
        "plans": results, "units": unit_rows, "loss_leaders": low_units,
        "ad_check": ad_check(cfg, results, units, ads or [], ads_date),
        "comp_set": {"survey": compset_info.get("survey"), "used": compset_info.get("used", []),
                     "skipped": compset_info.get("skipped", []),
                     "status": {k: v.get("status") for k, v in compset_info.get("comp_set", {}).items()}},
        "construction": con_info,
        "amenity_premiums": {
            "premiums": reg["premiums"],
            "review": am.review(cfg, reg, units, leased_ids, stage, today) if ac.get("enabled") else [],
            "implied_spread": am.implied_spread(units, {str(u["unit_id"]) for u in units if is_loss_leader(u, cfg)}),
            "intake": am.intake_rows(cfg, units, reg),
        },
        "fees": _fees(cfg, compset_info, leases, charges, today),
        "expirations_by_month": {f"{y}-{m:02d}": v for (y, m), v in sorted(expirations.items())},
        "funnel": fun,
        "seasonality": {"price_adj_pct": round(season_adj, 4), "forward_index": round(season_idx, 3),
                        "own_weight": season["own_weight"], "own_months": season["own_months"],
                        "guest_cards_last_12": season["guest_cards_last_12"],
                        "index": {xp.MONTH_KEYS[m - 1]: round(v, 3) for m, v in season["index"].items()}},
        "expiration_profile": xp.profile_rows(profile, caps, season, cfg),
        "expiration_premium_scale": round(xscale, 3),
        "vacancy_cost": {k: v for k, v in vac.items() if k != "_cost"},
        "leaseup_projection": profile["projection"],
        "renewals": renewal_offers(cfg, leases, {r.floorplan: r.market.market_rent for r in results if r.market.market_rent},
                                   profile, caps, season, today,
                                   plan_new_lease={r.floorplan: r.recommended_effective for r in results
                                                   if r.recommended_effective}, exposure_scale=xscale,
                                   base_plans=base_plans),
    }


def _fees(cfg: Config, compset_info: dict, leases: list[dict], charges: list[dict] | None, today: date) -> dict | None:
    if not cfg.section("fees").get("enabled"):
        return None
    from .compset import latest_survey
    from .fees import fee_report
    rows = []
    if compset_info.get("survey"):
        _, rows = latest_survey(cfg.key, today, cfg.section("compset").get("max_survey_age_days", 21))
    return fee_report(cfg, compset_info.get("comp_set", {}), leases, rows, charges)


def _pace_driver(f: dict, adj: float) -> str:
    t = (f"Lease pace {f['pace_per_week']:.2f}/wk ({f['signed']:g} signed + {f['live_applications']} live applications "
         f"in {f['recent_weeks']} wks) vs {f['required_per_week']:.2f}/wk needed ({f['required_note']})")
    funnel = (f"; funnel {f['leads']:g} leads, {f['tours']:g} tours, {f['applications']:g} applications, "
              f"lead-to-app {f['lead_to_app']:.0%} vs {f['baseline_lead_to_app']:.0%} baseline")
    if f.get("traffic_ratio") is not None:
        funnel += f", traffic {f['traffic_ratio']:.0%} of seasonal normal"
    tail = f" -> {adj:+.1%}"
    if f["cut_share_kept"] < 1:
        tail += f" (only {f['cut_share_kept']:.0%} of the {f['raw_adj_pct']:+.1%} pace cut: {f['diagnosis']})"
    elif f["diagnosis"]:
        tail += f" ({f['diagnosis']})"
    return t + funnel + tail


def _interp(points: list[list[float]], x: float) -> float:
    pts = sorted(points)
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def occupancy_position(stage: str, leased_share: float, cfg: Config) -> tuple[float, str]:
    """Where to price vs. leveled comps given occupancy.

    Lease-up: start ``leaseup_start_discount_pct`` below market and step up toward
    zero as the leased share approaches the stabilized threshold.
    Stabilized: follow ``occupancy_curve`` (below ~90% priced under market, above
    ~95% priced over it), plus a premium for occupancy above budget.
    """
    oc = cfg.section("occupancy")
    lc = cfg.section("leaseup")
    if stage == "lease_up":
        progress = min(1.0, leased_share / lc["stabilized_threshold"])
        adj = -oc["leaseup_start_discount_pct"] * (1 - progress) ** oc["leaseup_taper_power"]
        return adj, (f"Lease-up position: {leased_share:.0%} leased of a {lc['stabilized_threshold']:.0%} "
                     f"stabilization target, so priced below stabilized comps")
    adj = _interp(oc["occupancy_curve"], leased_share)
    note = f"Occupancy {leased_share:.0%} on the occupancy curve"
    budget = cfg.prop.get("budget_occupancy") or oc.get("budget_occupancy")
    if budget and leased_share > budget:
        extra = min(oc["over_budget_max_pct"], oc["over_budget_pct_per_point"] * (leased_share - budget) * 100)
        adj += extra
        note += f", {(leased_share - budget) * 100:.1f} pts over the {budget:.0%} budget"
    return adj, note


def construction_position(cfg: Config, units: list[dict], today: date) -> tuple[float, str, dict]:
    """Discount while the site is under construction or in rehab (LC 2026-12-18).

    Renters like new but not living next to a job site, so price under the
    leveled market while work is visible, easing as the work finishes:
    - under construction: by the share of units delivered (Entrata available
      date on or before today), along ``construction_curve``; then
      ``post_completion_pct`` for ``post_completion_days`` after the last delivery
      (landscaping, punch list).
    - rehab: by ``property.rehab_share_complete`` along ``rehab_curve``.
    ``status`` is auto (from Entrata delivery dates), under_construction, rehab or none;
    a property file can set it under [construction] or property.construction_status.
    """
    cc = cfg.section("construction")
    info: dict = {"status": "none", "adjacent_buildings": cc.get("adjacent_buildings", []),
                  "adjacent_extra_pct": cc.get("adjacent_extra_pct", 0.0)}
    if not cc.get("enabled", False):
        return 0.0, "", info
    status = cfg.prop.get("construction_status") or cc.get("status", "auto")
    if status == "rehab":
        share = float(cfg.prop.get("rehab_share_complete", cc.get("rehab_share_complete", 0.0)))
        adj = _interp(cc["rehab_curve"], share)
        info.update(status="rehab", share_complete=share)
        return adj, f"Rehab {share:.0%} complete, priced below comps while work is visible", info
    built = cfg.prop.get("year_built")
    if status == "auto" and built and int(built) < today.year - 1:
        # An existing property: future available dates are turnover (notice, make-ready), not deliveries.
        return 0.0, "", info
    horizon = today + timedelta(days=cc.get("ignore_delivery_after_days", 270))
    dates = [(_d(u.get("available_date")), u) for u in units]
    dated = [(d, u) for d, u in dates if d]
    ignored = [u["unit_number"] for d, u in dated if d > horizon]
    dated = [(d, u) for d, u in dated if d <= horizon]
    if not dated:
        return 0.0, "", info
    delivered = sum(1 for d, _ in dated if d <= today)
    share = delivered / len(dated)
    last = max(d for d, _ in dated)
    info.update(delivered_units=delivered, scheduled_units=len(dated), last_delivery=last.isoformat(),
                ignored_far_dates=ignored)
    if status == "auto":
        status = "under_construction" if last > today else "none"
        if status == "none" and (today - last).days <= cc.get("post_completion_days", 0):
            status = "post_completion"
    info["status"] = status
    if status == "under_construction":
        adj = _interp(cc["construction_curve"], share)
        info["share_delivered"] = round(share, 3)
        return adj, (f"Under construction: {delivered} of {len(dated)} units delivered, last building due "
                     f"{last:%b %-d, %Y}; priced below comps while the site is active"), info
    if status == "post_completion":
        return -cc.get("post_completion_pct", 0.0), (f"Construction finished {last:%b %-d, %Y}; small discount "
                                                    f"through the punch-list period"), info
    return 0.0, "", info


def concession_cap(stage: str, leased_share: float, cfg: Config) -> tuple[float, str]:
    """Most weeks free allowed now. Lease-up: from leaseup_start_weeks down to
    leaseup_end_weeks as leasing reaches stabilization. Stabilized: weeks_curve by
    occupancy (more under 90%, none at 95%+). Never above concessions.max_weeks."""
    kc = cfg.section("concessions")
    lc = cfg.section("leaseup")
    if stage == "lease_up":
        progress = min(1.0, leased_share / lc["stabilized_threshold"])
        cap = kc["leaseup_end_weeks"] + (kc["leaseup_start_weeks"] - kc["leaseup_end_weeks"]) * (1 - progress)
        note = f"Concession cap {cap:.1f} weeks for a lease-up at {leased_share:.0%} leased"
    else:
        cap = _interp(kc["weeks_curve"], leased_share)
        note = f"Concession cap {cap:.1f} weeks at {leased_share:.0%} occupancy"
    return min(cap, kc["max_weeks"]), note


def split_levers(base: float, weeks: float, target_eff: float, term: int, kc: dict, gc: dict,
                 market: float | None) -> tuple[float, float]:
    """Deliver ``target_eff`` through base rent and weeks free.

    concession_first: hold face rent and solve for weeks free; move base only
    when weeks would exceed max_weeks (down) or fall below zero (up).
    base_first: move base toward the target first, then cover what the per-run
    guardrail blocks with weeks free.
    Base moves are always limited by max_increase/max_decrease_pct_per_run.
    """
    term_weeks = term * 52 / 12
    lo_base = base * (1 - gc["max_decrease_pct_per_run"])
    hi_base = base * (1 + gc["max_increase_pct_per_run"])
    if market:  # never leave face rent above the ceiling band if the guardrail allows a move
        hi_base = min(hi_base, max(base, gc["ceiling_pct_of_market"] * market))

    if not kc["enabled"]:
        return _clip(target_eff, lo_base, hi_base), 0.0

    def weeks_for(b: float) -> float:
        return (1 - target_eff / b) * term_weeks

    if kc["mode"] == "base_first":
        new_base = _clip(target_eff, lo_base, hi_base)
    else:
        new_base = _clip(base, lo_base, hi_base)
        w = weeks_for(new_base)
        if w > kc["max_weeks"]:  # concession alone can't get there: lower base too
            needed = target_eff / (1 - kc["max_weeks"] / term_weeks)
            new_base = _clip(needed, lo_base, hi_base)
        elif w < 0:  # demand supports more than face rent: raise base
            new_base = _clip(target_eff, lo_base, hi_base)
    w = _clip(weeks_for(new_base), 0.0, kc["max_weeks"])
    w = math.floor(w * 2 + 1e-9) / 2  # half-week steps, rounded down
    if w < kc["min_weeks"]:
        w = 0.0
    return new_base, w
