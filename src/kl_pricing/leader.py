"""Loss leader: one unit at a sharp "from" price instead of cutting a whole plan (LC 2026-12-19).

A low advertised "from" price pulls traffic, while the rest of the plan keeps
its rent, so the rent roll, renewal comparisons and next year's baseline don't
reset lower. It is the right tool only when the plan's problem is traffic:

- the funnel says prospects convert normally but there are too few of them
  (not "they tour and don't apply", which is a price/value problem, and not
  "applications stall", which is a process problem);
- the plan has at least ``min_vacant_units`` units vacant or ready soon.

The leader is the least desirable vacant unit: fewest premiums, then longest on
market. A plan that already has a low-priced unit gets no second one. The rest of the plan skips the traffic-limited pace cut.
"""
from __future__ import annotations

from datetime import date, timedelta

from .config import Config
from .presentation import present_rent


def suggest(cfg: Config, plan: str, fp_sig: dict | None, avail: list[dict], today: date, rec_base: float | None,
            cur_base: float | None, pace_applied: float, unit_premiums: dict[str, float],
            low_units: list[dict] | None = None) -> dict | None:
    lc = cfg.section("loss_leader")
    fc = cfg.section("funnel")
    pc = cfg.section("presentation")
    if not lc.get("enabled") or not fp_sig or not rec_base:
        return None
    soon = today + timedelta(days=lc["ready_within_days"])
    leaders = [r for r in low_units or [] if r["tagged"] and r["discount_pct"] >= 0.005]
    unmarked = [r for r in low_units or [] if not r["tagged"]]
    tagged = {r["unit_number"] for r in low_units or [] if r["tagged"]}
    vacant = [u for u in avail if u["unit_number"] not in tagged and u.get("available_date") and date.fromisoformat(u["available_date"]) <= soon]
    poor = fc["poor_conversion_ratio"]
    why_not = None
    if leaders:
        why_not = f"plan already has a loss leader: unit {leaders[0]['unit_number']} at ${leaders[0]['base_rent']:,.0f}"
    elif unmarked:
        why_not = (f"unit {unmarked[0]['unit_number']} is already {unmarked[0]['discount_pct']:.0%} below the plan at "
                   f"${unmarked[0]['base_rent']:,.0f}, with no loss-leader tag in Entrata")
    elif fp_sig["raw_adj_pct"] >= 0:
        why_not = "plan is leasing on pace"
    elif fp_sig["conversion_ratio"] <= poor:
        why_not = "prospects tour but don't apply, so price/value is the problem, not traffic"
    elif fp_sig["close_ratio"] <= poor:
        why_not = "applications stall before signing; fix the process first"
    elif fp_sig.get("traffic_ratio") is not None and fp_sig["traffic_ratio"] >= 1.0:
        why_not = "traffic is at or above normal"
    elif len(vacant) < lc["min_vacant_units"]:
        why_not = f"only {len(vacant)} vacant or ready within {lc['ready_within_days']} days (needs {lc['min_vacant_units']})"
    if why_not:
        return {"suggested": False, "reason": why_not}

    rest_raw = rec_base / (1 + pace_applied) if pace_applied < 0 else rec_base
    rest = present_rent(rest_raw, cur_base, pc).price if pc.get("enabled") else round(rest_raw)
    disc = min(lc["max_discount_pct"], max(lc["min_discount_pct"], lc["discount_pct"], 2 * abs(fp_sig["raw_adj_pct"])))
    leader_price = present_rent(rest * (1 - disc), rest, pc).price if pc.get("enabled") else round(rest * (1 - disc))

    def dom(u):
        d = u.get("available_date")
        return (today - date.fromisoformat(d)).days if d else 0
    pick = min(vacant, key=lambda u: (unit_premiums.get(str(u["unit_number"]), 0.0), -dom(u), str(u["unit_number"])))
    plan_cut_cost = max(0.0, rest - rec_base) * len(vacant)
    leader_cost = rest - leader_price
    return {
        "suggested": True, "unit_number": pick["unit_number"], "leader_rent": leader_price, "rest_of_plan_rent": rest,
        "plan_cut_rent": rec_base, "discount_pct": round(1 - leader_price / rest, 4), "vacant_units": len(vacant),
        "monthly_cost_plan_cut": round(plan_cut_cost), "monthly_cost_leader": round(leader_cost),
        "reason": (f"short on traffic with {len(vacant)} vacant: advertise unit {pick['unit_number']} from "
                   f"${leader_price:,.0f} and keep the rest at ${rest:,.0f} instead of ${rec_base:,.0f} for the whole plan"),
    }
