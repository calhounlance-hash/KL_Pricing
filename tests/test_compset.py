from datetime import date

from kl_pricing.comps import Comp, feature_adjustment
from kl_pricing.compset import survey_comps
from kl_pricing.config import load_config

CFG = load_config("alverton")


def _comp(features):
    return Comp(id="x", address="a", property_type="Survey", status="Active", bedrooms=3, bathrooms=2.5,
                sqft=1500, rent=2500.0, year_built=2024, days_on_market=None, removed_date=None,
                distance_mi=0.4, correlation=None, source="survey", features=features)


def test_comp_with_more_amenities_is_leveled_down():
    subject = {"garage_cars": 2, "pedestrian_score": 20, "required_monthly_fees": 69,
               "_values": CFG.section("adjustments")}
    adj = {}
    v = CFG.section("adjustments")
    total = feature_adjustment(_comp({"pool": True, "fitness": True, "garage_cars": 1, "pedestrian_score": 20}), subject, adj)
    assert adj["amenities_usd"] == -(v["pool"] + v["fitness"])
    assert adj["garage_usd"] == v["garage_per_car"]
    assert adj["fees_usd"] == -69
    assert total == adj["amenities_usd"] + adj["garage_usd"] + adj["fees_usd"]


def test_unknown_garage_counts_as_equal():
    subject = {"garage_cars": 2, "_values": CFG.section("adjustments")}
    adj = {}
    feature_adjustment(_comp({}), subject, adj)
    assert adj["garage_usd"] == 0


def test_survey_only_uses_active_comps_and_normalizes_total_price():
    comps, info = survey_comps(CFG, date(2026, 12, 18))
    keys = {c.comp_key for c in comps}
    assert keys <= {k for k, m in info["comp_set"].items() if m["status"] == "active"}
    oak = next(c for c in comps if c.comp_key == "oak_lake" and "Beachwood" in c.address)
    assert oak.base_rent == 2666 - 182 and oak.rent == 2666  # total effective cost, no public concession


def test_bath_and_usd_size_adjustments():
    from kl_pricing.comps import adjust_comp
    from kl_pricing.config import FloorPlan
    cc = {**CFG.section("comps"), "unit_adjust_method": "usd"}
    fp = FloorPlan("P", 3, 2.5, 1600)
    c = _comp({})
    c.bathrooms, c.property_type = 3.5, "Townhouse"
    a = adjust_comp(c, fp, cc, date(2026, 12, 18))
    assert round(a.adjusted_rent, 2) == round(2500 + cc["usd_per_sqft"] * 100 - cc["bath_adjust_usd"], 2)
