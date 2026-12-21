from datetime import date

from kl_pricing.config import load_config
from kl_pricing.expirations import (exposure_adj, expiration_profile, lease_end, monthly_caps, price_terms,
                                    seasonal_index)
from kl_pricing.renewals import choose_increase, renewal_offers

CFG = load_config("alverton")
TODAY = date(2026, 12, 18)


def _flat_profile(total=60, per_month=3.0):
    return {"total_units": total, "counts": {m: per_month for m in range(1, 13)}}


def test_lease_end_is_day_before_anniversary():
    assert lease_end(date(2026, 12, 18), 12) == date(2027, 12, 17)
    assert lease_end(date(2027, 1, 31), 1) == date(2027, 2, 27)


def test_default_seasonality_peaks_in_summer_and_sums_to_twelve():
    s = seasonal_index(CFG, [], TODAY)
    assert abs(sum(s["index"].values()) - 12) < 1e-9
    assert s["index"][8] > s["index"][12]
    assert s["own_weight"] == 0


def test_own_traffic_blends_in_after_a_year():
    leads = [{"created_on": f"{y}-{m:02d}-05", "status": "Guest Card"} for y in (2025, 2026) for m in range(1, 13)
             for _ in range(10 if m != 3 else 30)]
    s = seasonal_index(CFG, leads, TODAY)
    assert s["own_weight"] > 0 and s["index"][3] > seasonal_index(CFG, [], TODAY)["index"][3]


def test_caps_follow_lc_seasons():
    import copy
    manual = copy.deepcopy(CFG)
    manual.raw["expirations"]["cap_source"] = "manual"
    caps = monthly_caps(manual, seasonal_index(manual, [], TODAY))
    assert caps[7] == 0.12 and caps[4] == 0.08 and caps[10] == 0.06 and caps[1] == 0.03


def test_blended_caps_lean_toward_peak_demand():
    s = seasonal_index(CFG, [], TODAY)
    caps = monthly_caps(CFG, s)
    assert CFG.section("expirations")["cap_source"] == "blend"
    assert caps[7] > caps[1] and caps[8] > caps[12]
    assert abs(sum(caps.values()) - sum(CFG.section("expirations")["monthly_cap"].values())) < 1e-9


def test_window_caps_smooth_lumpy_months():
    from kl_pricing.expirations import window_share_cap
    caps = {m: 0.05 for m in range(1, 13)}
    counts = {m: 0 for m in range(1, 13)}
    counts[9] = 4  # 4 of 56 in September alone is over a 5% month, but Aug-Oct has room
    share, cap = window_share_cap(CFG, counts, caps, 56, 9)
    assert share < cap


def test_exposure_premium_and_room_discount_are_capped():
    ec = CFG.section("expirations")
    assert exposure_adj(CFG, 0.50, 0.03) == ec["over_cap_max_pct"]
    assert exposure_adj(CFG, 0.0, 0.12) == -ec["under_cap_max_pct"]


def test_short_terms_cost_more_and_winter_expirations_are_penalized():
    s = seasonal_index(CFG, [], TODAY)
    caps = monthly_caps(CFG, s)
    rows = {r["term_months"]: r for r in price_terms(CFG, 2000, date(2026, 12, 18), _flat_profile(), caps, s)}
    assert rows[9]["rent"] >= rows[12]["rent"]
    # 12 months ends in December (3% cap, 5% share): 18 months ends in June (12% cap) and is cheaper.
    assert rows[18]["rent"] < rows[12]["rent"]
    assert rows[18]["promote"] or rows[24]["promote"] or rows[15]["promote"]
    assert rows[24]["lock_in_pct"] > 0


def test_step_up_reduces_lock_in():
    s = seasonal_index(CFG, [], TODAY)
    caps = monthly_caps(CFG, s)
    import copy
    cfg = copy.deepcopy(CFG)
    cfg.raw["expirations"]["step_up_enabled"] = True
    a = {r["term_months"]: r for r in price_terms(CFG, 2000, TODAY, _flat_profile(), caps, s)}
    b = {r["term_months"]: r for r in price_terms(cfg, 2000, TODAY, _flat_profile(), caps, s)}
    assert b[24]["lock_in_pct"] < a[24]["lock_in_pct"] and b[24]["year2_rent"] > b[24]["rent"]


def test_leaseup_projection_counts_unleased_units():
    units = [{"unit_id": i, "unit_number": str(i), "available_date": "2027-01-15"} for i in range(10)]
    prof = expiration_profile(CFG, [], units, TODAY, "lease_up")
    assert len(prof["projection"]) == 10
    assert abs(sum(prof["projected"].values()) - 10 * CFG.section("leaseup_plan")["projection_weight"]) < 1e-9


def test_renewal_never_reduces_and_respects_caps():
    s = seasonal_index(CFG, [], TODAY)
    rc = CFG.section("renewals")
    above = choose_increase(CFG, 2000, 50, 1500, date(2027, 4, 30), s)
    assert above["increase_pct"] == rc["min_increase_pct"]
    below = choose_increase(CFG, 1500, 50, 2000, date(2027, 4, 30), s)
    assert 0 < below["increase_pct"] <= rc["max_increase_pct"] + 1e-9
    assert below["increase_pct"] * 1500 <= rc["max_increase_usd"] + 1e-6


def test_renewal_offers_rows():
    s = seasonal_index(CFG, [], TODAY)
    caps = monthly_caps(CFG, s)
    leases = [{"status_id": 4, "unit_id": 1, "unit_number": "1A", "floorplan": "Whitley", "rent": 2000.0,
               "other_monthly_charges": 69.0, "lease_end": "2027-03-31", "is_month_to_month": 0, "lease_id": 9}]
    rows = renewal_offers(CFG, leases, {"Whitley": 2100.0}, _flat_profile(), caps, s, TODAY,
                          plan_new_lease={"Whitley": 1950.0})
    assert len(rows) == 1 and rows[0]["rec_rent_12"] >= 2000 and rows[0]["offer_by"] == "2026-12-31"
    assert all(rows[0][f"rent_{t}"] >= 2000 for t in CFG.section("renewals")["term_options"])


def test_vacancy_cost_by_move_out_month_and_weight_waits_for_history():
    from kl_pricing.expirations import vacancy_cost
    leases = [
        {"unit_id": 1, "status_id": 6, "move_in_date": "2024-01-01", "move_out_date": "2024-07-31", "rent": 1000},
        {"unit_id": 1, "status_id": 4, "move_in_date": "2024-08-30", "rent": 1000, "concession_total": 0},
        {"unit_id": 2, "status_id": 6, "move_in_date": "2024-01-01", "move_out_date": "2024-12-01", "rent": 1000},
        {"unit_id": 2, "status_id": 4, "move_in_date": "2025-02-28", "rent": 1000, "concession_total": 500},
    ]
    v = vacancy_cost(CFG, leases, date(2025, 3, 1))
    rows = {r["month"]: r for r in v["rows"]}
    assert rows["Jul"]["cost_months_of_rent"] < rows["Dec"]["cost_months_of_rent"]
    assert v["move_outs"] == 2 and v["cap_weight"] == 0.0   # too little history to move the caps
