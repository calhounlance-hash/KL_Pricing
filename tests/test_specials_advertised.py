"""Specials text, base rent vs fees, loss-leader tags and the ad check. All rents here are made up."""
from datetime import date
from types import SimpleNamespace

import pytest

from kl_pricing.advertised import ad_check, is_loss_leader, leader_rows, load_ads
from kl_pricing.comps import Comp, market_rent_for
from kl_pricing.config import FloorPlan, load_config
from kl_pricing.entrata import normalize_specials, normalize_units, unit_base_rent, unit_fees
from kl_pricing.fees import subject_fee_total
from kl_pricing.leader import suggest
from kl_pricing.recommend import recommend
from kl_pricing.specials import current_special, lease_check_flags, parse_special, recent_concessions

CFG = load_config("alverton")
TODAY = date(2026, 12, 31)
MONTH = round(52 / 12, 2)


@pytest.mark.parametrize("text,weeks", [
    ("1st Month Free", MONTH), ("First month free", MONTH), ("First full month free on select units.", MONTH),
    ("Get your first full month free!", MONTH), ("One Month Free", MONTH), ("1 month free on a 12+ month lease", MONTH),
    ("Get two month's free!", 8.67), ("Two months free", 8.67), ("First two months free", 8.67),
    ("6 Weeks Free!!", 6), ("eight weeks of free rent", 8), ("Enjoy a free month", MONTH), ("1.5 months free", 6.5),
    ("Half off your first month", 2.17), ("Up to two months free", 8.67),
    ("Several weeks free", None), ("Grand opening special", None), ("$500 off", None), ("First month fee", None),
    ("60 months free", None)])
def test_weeks_free(text, weeks):
    p = parse_special(text)
    assert p["weeks_free"] == weeks
    assert p["unread"] == (weeks is None)


def test_special_terms_dates_and_limits():
    p = parse_special("1 month free on a 12+ month lease signed by 12/31/2026 with move-in by 1/15/2027.")
    assert (p["lease_term_months"], p["end_date"], p["limited"]) == (12, "2026-12-31", "")
    assert parse_special("one month free on a 13-month lease term")["lease_term_months"] == 13
    assert parse_special("Up to two months free on select units")["limited"] == "up to, select units"
    assert parse_special("6 weeks free in October")["month_named"] == "October"


def _sp(text, active=True, **kw):
    return {"active": active, "header": text, "body": "", **kw}


def test_unread_and_ended_specials_are_flagged_not_silent():
    r = current_special([_sp("Ask about our deal")], TODAY)
    assert r["weeks_free"] == 0 and "could not be read" in r["flags"][0]
    ended = [_sp("One month free signed by 12/31/2026")]
    assert current_special(ended, TODAY)["weeks_free"] == MONTH          # last day still counts
    r = current_special(ended, date(2027, 1, 4))
    assert r["weeks_free"] == 0 and "ended" in r["flags"][0]
    assert current_special([_sp("Two months free", active=False)], TODAY) == {"weeks_free": 0.0, "special": None, "flags": []}
    # An older snapshot stored no weeks for this wording; the text is read again.
    assert current_special([_sp("1st Month Free", weeks_free=None)], TODAY)["weeks_free"] == MONTH


def test_footer_is_read():
    res = {"PhysicalProperty": {"Property": {"Concession": {
        "@attributes": {"Active": 1}, "DescriptionHeader": "First month fee", "DescriptionFooter": "First month free"}}}}
    assert normalize_specials(res)[0]["weeks_free"] == MONTH


def test_recent_concessions():
    def l(day, conc, **kw):
        return {"status_id": 4, "interval_type": "Application", "signed_date": day, "rent": 1000, "concession_total": conc, **kw}
    rc = recent_concessions([l("2026-12-01", 1000), l("2026-12-02", 0), l("2026-12-03", 0), l("2026-01-01", 1000),
                             l("2026-12-04", 1000, interval_type="Renewal")], TODAY)
    assert (rc["new_leases"], rc["with_concession"], rc["median_weeks_given"]) == (3, 1, 4.3)
    assert "only 1 of the last 3" in lease_check_flags(4.33, rc)[0]
    assert lease_check_flags(0, rc) == []


def _raw_unit(rent, base, amenity=None):
    space = {"unitNumber": "1", "availabilityStatus": "Vacant Ready (Available)", "effectiveRent": rent, "webVisible": 1,
             "rent": {"termRent": [{"leaseTerm": "12 Months", "rent": rent, "baseRent": base}, {"rent": rent}]}}
    if amenity:
        space["amenities"] = {"amenity": [{"name": amenity}]}
    return {"properties": {"property": [{"units": {"unit": [{"id": 1, "floorplanName": "A", "unitSpaces": {"unitSpace": [space]}}]}}]}}


def test_units_keep_base_rent_and_fees_apart():
    u = normalize_units(_raw_unit("1,085.00", "1,000.00", "Loss Leader"))[0]
    assert (u["rent_12mo"], unit_base_rent(u), unit_fees(u)) == (1085, 1000, 85)
    assert is_loss_leader(u, CFG)
    old = {"rent_12mo": 1085}        # snapshot from before base rent was kept
    assert unit_base_rent(old) == 1085 and unit_fees(old) is None


def test_fee_total_never_counts_the_same_fee_twice():
    cfg = SimpleNamespace(section=lambda n: {"required_monthly_fees": 55})
    assert subject_fee_total(cfg, 55, None) == 55
    assert subject_fee_total(cfg, 115, None) == 115
    assert subject_fee_total(cfg, 0, None) == 55
    assert subject_fee_total(cfg, 24, {"outside_rent": 30}) == 54


def test_market_rent_is_base_rent_once_fees_are_known():
    fp = FloorPlan("A", 3, 2, 1500)
    comps = [Comp(id=str(i), address=f"{i} St", property_type="Townhouse", status="Active", bedrooms=3, bathrooms=2, sqft=1500,
                  rent=2000.0, year_built=2024, days_on_market=5, removed_date=None, distance_mi=1.0, correlation=None,
                  source="listing") for i in range(6)]
    subj = {"_values": {}}
    avm = {"data": {"rent": 2000.0}}
    total = market_rent_for(fp, comps, avm, CFG, TODAY, subj).market_rent
    base = market_rent_for(fp, comps, avm, CFG, TODAY, {**subj, "_fees_in_rent": 85, "_fee_total": 85}).market_rent
    assert total - base == pytest.approx(85)


def _u(n, base, plan, tag=False, status="Vacant Ready (Available)", fee=50.0):
    return {"unit_id": n, "unit_number": n, "floorplan": plan, "status": status, "available_date": "2026-12-20",
            "asking_rent": base + fee, "rent_12mo": base + fee, "base_rent_12mo": base, "required_fees": fee,
            "web_visible": 1, "building": None, "amenities": ["Loss Leader"] if tag else []}


def _run(units, specials=()):
    return recommend(CFG, units, [], list(specials), {"avm": {}}, TODAY)


def test_leader_never_sets_the_plan_rent_and_keeps_its_price():
    plan = next(iter(CFG.floorplans))
    units = [_u("L1", 1500, plan, True), _u("L2", 1510, plan, True), _u("L3", 1520, plan, True), _u("R1", 2000, plan),
             _u("R2", 2000, plan)]
    rec = _run(units, [_sp("1st Month Free")])
    p = rec["plans"][0]
    assert p.current_base == 2000 and p.fees_in_rent == 50 and p.row()["current_total"] == 2050
    assert p.current_concession_weeks == MONTH
    by = {u["unit_number"]: u for u in rec["units"]}
    assert by["L1"]["recommended_base"] == 1500 and by["L1"]["loss_leader"] and not by["R1"]["loss_leader"]
    assert by["R1"]["recommended_base"] == p.recommended_base
    assert p.row()["loss_leader_units"] == "L1; L2; L3"
    assert {r["unit_number"] for r in rec["amenity_premiums"]["implied_spread"]} == set()


def test_only_leaders_open_uses_the_rest_of_the_plan():
    plan = next(iter(CFG.floorplans))
    rec = _run([_u("L1", 1500, plan, True), _u("O1", 2000, plan, status="Occupied (Unavailable)")])
    p = rec["plans"][0]
    assert p.current_base == 2000
    assert any("Only loss leaders are open" in d for d in p.drivers)


def test_untagged_low_unit_is_flagged_not_treated_as_a_leader():
    plan = next(iter(CFG.floorplans))
    units = [_u("X", 1800, plan)] + [_u(f"R{i}", 2000, plan) for i in range(3)]
    rec = _run(units)
    row = rec["loss_leaders"][0]
    assert row["unit_number"] == "X" and not row["tagged"] and "no loss-leader tag" in row["note"]
    assert rec["units"][0]["loss_leader"] is False


def test_no_second_leader_is_suggested():
    sig = {"raw_adj_pct": -0.03, "conversion_ratio": 1.0, "close_ratio": 1.0, "traffic_ratio": 0.7}
    avail = [{"unit_number": str(i), "available_date": "2026-12-01"} for i in range(4)]
    for tagged, words in ((True, "already has a loss leader: unit 2"), (False, "no loss-leader tag")):
        low = [{"unit_number": "2", "tagged": tagged, "discount_pct": 0.1, "base_rent": 1800}]
        r = suggest(CFG, "A", sig, avail, TODAY, 2000, 2050, -0.01, {}, low)
        assert not r["suggested"] and words in r["reason"]


def test_ad_check(tmp_path):
    units = [_u("L", 1500, "A", True), _u("R", 2000, "A"), _u("B1", 1200, "B")]
    plans = [SimpleNamespace(floorplan=f, current_base=b, current_concession_weeks=0) for f, b in (("A", 2000), ("B", 1200), ("C", 900))]
    d = tmp_path / "ad_checks" / "k"
    d.mkdir(parents=True)
    (d / "2026-12-31.csv").write_text("floorplan,advertised_rent,advertised_fees,source\nA,2000,0,Website\nB,1250,,Website\n")
    day, ads = load_ads("k", TODAY, tmp_path)
    a, b, c = ad_check(CFG, plans, units, ads, day)
    assert "$500 above" in a["check"] and "loss leader the ad does not show" in a["check"]
    assert b["check"] == "matches" and c["check"] == "no advertised price on file"
    assert load_ads("k", date(2027, 2, 1), tmp_path) == (None, [])
    assert leader_rows(CFG, "A", units[:2], 2000)[0]["discount_pct"] == 0.25
