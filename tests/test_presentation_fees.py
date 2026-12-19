import tomllib
from datetime import date

from kl_pricing import amenities as am
from kl_pricing.config import CONFIG_DIR, load_config
from kl_pricing.fees import credited_value, summarize
from kl_pricing.leader import suggest
from kl_pricing.presentation import ending_flag, present_concession, present_rent

with open(CONFIG_DIR / "defaults.toml", "rb") as f:
    D = tomllib.load(f)
PC, FC = D["presentation"], D["fees"]


def test_endings_are_precise():
    for target in (999, 1000, 1495, 1250, 978):
        p = present_rent(target, None, PC).price
        assert p % 10 in PC["allowed_last_digits"]
        assert not ending_flag(p, PC)


def test_increase_holds_under_hundred_line():
    # $994 -> $1,004 would cross $1,000 by only $4: stop under the line.
    r = present_rent(1004, 960, PC)
    assert r.price < 1000 and r.price > 960
    assert "held under $1,000" in r.note
    # Clears the line by enough: cross.
    assert present_rent(1036, 960, PC).price > 1030


def test_increase_blocked_by_current_just_under_line():
    r = present_rent(1006, 993, PC)
    assert r.price == 993


def test_cut_goes_under_line_when_cheap():
    r = present_rent(1206, 1260, PC)
    assert r.price < 1200 and r.price >= 1186
    # Far above the line: no extra cut.
    assert present_rent(1246, 1290, PC).price > 1240


def test_tiny_moves_skipped():
    assert present_rent(1013, 1010, PC).price == 1010


def test_renewal_crossing_line_for_a_few_dollars_holds():
    assert present_rent(1203, 1195, PC, renewal=True, floor=1195).price == 1195
    # A required minimum increase still crosses.
    assert present_rent(1203, 1195, PC, renewal=True, floor=1201).price >= 1201


def test_concession_display():
    assert present_concession(52 / 12, 2000, PC)["text"] == "1 month free"
    c = present_concession(2.0, 2289, PC)  # about $1,057
    assert c["text"].endswith("off")
    c = present_concession(2.0, 2100, PC)  # about $969 -> "$1,000 off"
    assert c["text"] == "$1,000 off"


def test_fee_value_and_summary():
    fees = {
        "internet": {"category": "internet", "amount": 75, "required": True, "value_usd": 60},
        "water": {"category": "water", "amount": 45, "required": True},
        "amenity": {"category": "amenity", "amount": 20, "required": True, "value_usd": 0},
        "admin": {"category": "admin", "frequency": "one_time", "amount": 240, "required": True},
        "pet": {"category": "pet_rent", "amount": 25},
    }
    assert credited_value(fees["water"], FC) == 45
    assert credited_value(fees["internet"], FC) == 60 * FC["value_share"]
    s = summarize(fees, FC)
    assert s["required_monthly"] == 140
    assert s["required_monthly_ex_utilities"] == 95
    assert s["required_one_time"] == 240 and s["pet_rent"] == 25


def test_premium_registry_and_review():
    cfg = load_config("alverton")
    reg = {"premiums": {"end": {"label": "End", "amount": 20, "status": "approved", "max": 40},
                        "view": {"label": "View", "amount": 10, "status": "proposed"}},
           "units": {"1": ["end"], "2": ["end"], "3": ["end"]}, "match": {"view": "pond view"}}
    units = [{"unit_id": i, "unit_number": str(i), "floorplan": "A", "amenities": ["Pond View"] if i == 9 else []}
             for i in range(1, 10)]
    assert am.unit_premium(reg, units[0], ["approved"])[0] == 20
    assert am.unit_premium(reg, units[8], ["proposed"])[0] == 10
    leased = {"1", "2", "3"}  # every end unit leased, no plain ones
    rows = {r["premium"]: r for r in am.review(cfg, reg, units, leased, "lease_up", date(2026, 12, 19))}
    assert rows["end"]["suggested"] > 20
    assert len(am.intake_rows(cfg, units, reg)) == 9


def _sig(**kw):
    s = {"raw_adj_pct": -0.03, "conversion_ratio": 1.0, "close_ratio": 1.0, "traffic_ratio": 0.7}
    s.update(kw)
    return s


def test_loss_leader_rules():
    cfg = load_config("alverton")
    today = date(2026, 12, 19)
    avail = [{"unit_number": str(i), "available_date": "2026-12-01"} for i in range(4)]
    ll = suggest(cfg, "A", _sig(), avail, today, 2000, 2050, -0.0105, {"0": 25})
    assert ll["suggested"] and ll["unit_number"] != "0"   # the unit with a premium is not the leader
    assert ll["leader_rent"] < ll["rest_of_plan_rent"]
    assert not suggest(cfg, "A", _sig(conversion_ratio=0.6), avail, today, 2000, 2050, -0.01, {})["suggested"]
    assert not suggest(cfg, "A", _sig(close_ratio=0.5), avail, today, 2000, 2050, -0.01, {})["suggested"]
    assert not suggest(cfg, "A", _sig(), avail[:2], today, 2000, 2050, -0.01, {})["suggested"]
