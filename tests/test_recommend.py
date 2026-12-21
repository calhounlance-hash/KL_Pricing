from datetime import date

from kl_pricing.cli import _load
from kl_pricing.comps import Comp, adjust_comp, collect_comps, weighted_median
from kl_pricing.config import DATA_DIR, FloorPlan, load_config
from kl_pricing.pull import latest_snapshot, load_rentcast
from kl_pricing.recommend import dom_adjustment, effective_rent, recommend, split_levers

CFG = load_config("alverton")
KC, GC, CC, DC = (CFG.section(s) for s in ("concessions", "guardrails", "comps", "demand"))


def _comp(**kw):
    base = dict(id="x", address="1 Main St, Charlotte, NC", property_type="Townhouse", status="Inactive",
                bedrooms=3, bathrooms=2.5, sqft=1500, rent=2000.0, year_built=2024, days_on_market=10,
                removed_date=None, distance_mi=1.0, correlation=None, source="listing")
    base.update(kw)
    return Comp(**base)


def test_size_adjustment_scales_with_elasticity():
    fp = FloorPlan("P", 3, 2.5, 1925)
    a = adjust_comp(_comp(sqft=1500), fp, CC, date(2026, 12, 17))
    assert abs(a.adjusted_rent - 2000 * (1925 / 1500) ** CC["size_elasticity"]) < 0.01


def test_stale_listing_haircut_and_age_uplift():
    fp = FloorPlan("P", 3, 2.5, 1500)
    a = adjust_comp(_comp(status="Active", days_on_market=200, year_built=2000), fp, CC, date(2026, 12, 17))
    assert a.adjustments["stale"] < 0 and a.adjustments["age"] > 0


def test_weighted_median():
    assert weighted_median([1, 2, 3], [1, 1, 10]) == 3
    assert weighted_median([1, 2, 3], [1, 1, 1]) == 2


def test_duplicate_relists_are_dropped():
    raw = {"avm": {}, "listings": {"data": [
        {"id": "a", "formattedAddress": "9024 Foggy Brooks Loop, Charlotte, NC", "price": 1900, "bedrooms": 3, "squareFootage": 1601},
        {"id": "b", "formattedAddress": "9024 Foggy Brooks Loop, Unit 1, Charlotte, NC", "price": 1900, "bedrooms": 3, "squareFootage": 1601},
    ]}}
    comps, _ = collect_comps(raw)
    assert len(comps) == 1


def test_effective_rent():
    assert abs(effective_rent(2600, 52 / 12 * 2, 12) - 2600 * 10 / 12) < 0.01


def test_concession_first_holds_base_and_solves_weeks():
    base, weeks = split_levers(2400, 8.67, 2200, 12, KC, GC, market=2300)
    assert base == 2400
    assert weeks == 4.0  # (1 - 2200/2400) * 52 = 4.33, rounded down to half weeks


def test_concession_capped_then_base_moves():
    base, weeks = split_levers(2400, 0, 1800, 12, KC, GC, market=1900)
    assert weeks == KC["max_weeks"]
    assert base < 2400 and base >= 2400 * (1 - GC["max_decrease_pct_per_run"]) - 0.01


def test_strong_demand_burns_off_concession_then_raises_base():
    base, weeks = split_levers(2000, 4, 2100, 12, KC, GC, market=2100)
    assert weeks == 0 and 2000 < base <= 2000 * (1 + GC["max_increase_pct_per_run"])


def test_base_first_mode():
    kc = {**KC, "mode": "base_first"}
    base, weeks = split_levers(2400, 0, 2200, 12, kc, GC, market=2300)
    assert base == 2400 * (1 - GC["max_decrease_pct_per_run"])
    assert weeks > 0


def test_dom_adjustment_steps():
    assert dom_adjustment(10, DC) == 0
    assert dom_adjustment(DC["dom_grace_days"] + 1, DC) == -DC["dom_step_pct"]
    assert dom_adjustment(1000, DC) == -DC["dom_max_pct"]


def test_end_to_end_on_committed_snapshot():
    snap = latest_snapshot(CFG)
    rec = recommend(CFG, _load(snap, "units"), _load(snap, "leases"), _load(snap, "specials"),
                    load_rentcast(CFG), date.fromisoformat(snap.name))
    assert {p.floorplan for p in rec["plans"]} == set(CFG.floorplans)
    for p in rec["plans"]:
        assert p.market.market_rent and p.market.comps_used >= CFG.section("comps")["min_comps"]
        assert p.recommended_base and 0 <= p.recommended_concession_weeks <= KC["max_weeks"]
        lo = p.current_effective * (1 - GC["max_effective_decrease_pct_per_run"]) - 1
        hi = p.current_effective * (1 + GC["max_effective_increase_pct_per_run"]) + 1
        assert lo <= p.target_effective <= hi


def test_occupancy_position():
    from kl_pricing.recommend import occupancy_position
    a, _ = occupancy_position("lease_up", 0.0, CFG)
    b, _ = occupancy_position("lease_up", 0.45, CFG)
    c, _ = occupancy_position("lease_up", 0.9, CFG)
    assert a < b < c == 0
    assert occupancy_position("stabilized", 0.88, CFG)[0] < 0 < occupancy_position("stabilized", 0.96, CFG)[0]


def test_concession_cap_tracks_occupancy():
    from kl_pricing.recommend import concession_cap
    assert concession_cap("lease_up", 0.0, CFG)[0] > concession_cap("lease_up", 0.6, CFG)[0] >= 2.0
    assert concession_cap("stabilized", 0.96, CFG)[0] == 0
    assert concession_cap("stabilized", 0.88, CFG)[0] > concession_cap("stabilized", 0.92, CFG)[0]


def test_construction_position_by_delivered_share():
    from kl_pricing.recommend import construction_position
    today = date(2026, 12, 18)
    units = ([{"unit_number": f"d{i}", "available_date": "2026-11-01"} for i in range(5)]
             + [{"unit_number": f"f{i}", "available_date": "2027-01-15"} for i in range(5)]
             + [{"unit_number": "model", "available_date": "2028-06-01"}])
    adj, note, info = construction_position(CFG, units, today)
    assert info["status"] == "under_construction" and info["ignored_far_dates"] == ["model"]
    assert round(adj, 4) == -0.03  # 50% delivered on the default curve
    # after the last delivery: small punch-list discount, then nothing
    adj2, _, info2 = construction_position(CFG, units, date(2027, 2, 1))
    assert info2["status"] == "post_completion" and adj2 == -0.01
    adj3, _, _ = construction_position(CFG, units, date(2027, 6, 1))
    assert adj3 == 0.0


def test_special_above_cap_burns_off_within_effective_step():
    # 8 weeks free today, cap now 2 weeks, model wants slightly lower effective rent.
    base, weeks = 1780.0, 8.0
    cur_eff = effective_rent(base, weeks, 12)
    target = cur_eff * 0.98
    capped = dict(KC, max_weeks=2.0)
    b, w = split_levers(base, weeks, target, 12, capped, GC, 1600.0)
    assert effective_rent(b, w, 12) > cur_eff * 1.05  # hard cap alone jumps effective rent
    gradual = dict(KC, max_weeks=min(weeks, KC["max_weeks"]))
    b, w = split_levers(base, weeks, target, 12, gradual, GC, 1600.0)
    assert effective_rent(b, w, 12) <= cur_eff * 1.01


def test_plan_with_no_asking_rent_opens_at_model_target():
    snap = latest_snapshot(CFG)
    units = _load(snap, "units")
    for u in units:
        for k in ("rent_12mo", "asking_rent", "market_rent", "base_rent"):
            if k in u:
                u[k] = None
    rec = recommend(CFG, units, _load(snap, "leases"), _load(snap, "specials"),
                    load_rentcast(CFG), date.fromisoformat(snap.name))
    for p in rec["plans"]:
        assert p.current_base is None
        assert p.recommended_base and p.recommended_concession_weeks == 0
        assert abs(p.recommended_base - p.target_effective) / p.target_effective < 0.03
