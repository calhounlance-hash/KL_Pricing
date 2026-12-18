from datetime import date, timedelta

from kl_pricing.config import load_config
from kl_pricing.entrata import normalize_lead_events
from kl_pricing.expirations import seasonal_index
from kl_pricing.funnel import PlanMap, funnel_signals, tour_rows

CFG = load_config("greenway_townes")
TODAY = date(2026, 12, 18)
PLANS = ["1 BR Renovated", "2 BR Renovated"]
SEASON = seasonal_index(CFG, [], TODAY)


def _units():
    out = []
    for i in range(10):
        out.append({"unit_id": f"a{i}", "unit_space_id": f"s{i}", "unit_number": f"a{i}", "floorplan": "1 BR Renovated",
                    "floorplan_id": "f1", "available_date": None})
        out.append({"unit_id": f"b{i}", "unit_space_id": f"t{i}", "unit_number": f"b{i}", "floorplan": "2 BR Renovated",
                    "floorplan_id": "f2", "available_date": None})
    return out


def _current(uid, plan):
    return {"lease_id": f"L{uid}", "status_id": 4, "interval_type": "Application", "unit_id": uid, "floorplan": plan,
            "application_date": "2025-01-01", "signed_date": "2025-01-02", "lease_start": "2025-01-05",
            "lease_end": "2027-06-30", "move_in_date": "2025-01-05"}


def _leads(n_per_week, weeks, beds, start_id=0):
    rows = []
    for w in range(weeks):
        for j in range(n_per_week):
            d = TODAY - timedelta(days=7 * w + 1 + j % 6)
            rows.append({"application_id": f"{start_id + w * 100 + j}", "created_on": d.isoformat(),
                         "status": "Guest Card Completed", "desired_bedrooms": beds})
    return rows


def _run(leases, leads, events=()):
    units = _units()
    leased = {}
    for l in leases:
        if l["status_id"] in (3, 4, 5):
            leased.setdefault(l["floorplan"], set()).add(l["unit_id"])
    return funnel_signals(CFG, units, leases, leads, list(events), PLANS, "stabilized", leased, SEASON, TODAY)


def test_lead_attribution_uses_plan_then_bedrooms_then_unit_share():
    pm = PlanMap(_units(), PLANS, {"1 BR Renovated": 1, "2 BR Renovated": 2})
    assert pm.lead({"desired_floorplan": "2 BR Renovated"}) == {"2 BR Renovated": 1.0}
    assert pm.lead({"desired_bedrooms": 1}) == {"1 BR Renovated": 1.0}
    assert pm.lead({"desired_floorplan": "1 BR Classic"}) == {"1 BR Renovated": 1.0}
    assert pm.lead({}) == {"1 BR Renovated": 0.5, "2 BR Renovated": 0.5}


def test_tours_skip_missed_and_count_each_prospect_once():
    pm = PlanMap(_units(), PLANS, {"1 BR Renovated": 1, "2 BR Renovated": 2})
    ev = [{"application_id": "1", "type_id": 78, "result": "Missed", "date": "2026-12-10", "unit_space_ids": []},
          {"application_id": "2", "type_id": 78, "result": "Completed", "date": "2026-12-10", "unit_space_ids": ["t1"]},
          {"application_id": "2", "type_id": 78, "result": "Completed", "date": "2026-12-12", "unit_space_ids": ["t1"]},
          {"application_id": "3", "type_id": 17, "result": None, "self_guided": True, "date": "2026-12-01",
           "appointment_date": "2026-12-03", "unit_space_ids": []},
          {"application_id": "4", "type_id": 17, "result": None, "self_guided": False, "date": "2026-12-01",
           "appointment_date": "2026-12-03", "unit_space_ids": []}]
    rows = tour_rows(ev, pm, {}, TODAY)
    assert len(rows) == 2
    assert {"2 BR Renovated": 1.0} in [w for _, w in rows]


def test_event_normalizer_drops_agent_names_and_free_text():
    raw = [{"applicationId": 5, "events": {"event": [{"eventId": 1, "typeId": 78, "type": "Tour", "date": "2026-12-01",
                                                      "eventReason": "Tour | Shown 1 Units By Jane Doe | Result: Completed",
                                                      "agentFirstName": "Jane", "agentLastName": "Doe",
                                                      "Comments": "called back", "eventResult": "Completed"}]}}]
    rows = normalize_lead_events(raw)
    text = repr(rows)
    assert "Jane" not in text and "Doe" not in text and "called back" not in text
    assert rows[0]["application_id"] == "5" and rows[0]["result"] == "Completed"


def test_slow_plan_with_normal_conversion_holds_most_of_the_cut():
    # 2 BR: 4 vacant, traffic well below its own history, converting normally -> traffic-limited.
    leases = [_current(f"a{i}", "1 BR Renovated") for i in range(10)] + [_current(f"b{i}", "2 BR Renovated") for i in range(6)]
    hist = _leads(6, 52, 2, start_id=100000)
    hist = [dict(l, created_on=(date.fromisoformat(l["created_on"]) - timedelta(days=42)).isoformat()) for l in hist]
    recent = _leads(2, 6, 2)

    def app(i, days_ago, signed):
        return {"lease_id": f"H{i}", "status_id": 6 if signed else 2, "interval_type": "Application", "unit_id": f"b{i % 10}",
                "floorplan": "2 BR Renovated", "application_date": (TODAY - timedelta(days=days_ago)).isoformat(),
                "signed_date": (TODAY - timedelta(days=days_ago - 2)).isoformat() if signed else None,
                "lease_start": None, "lease_end": None, "move_in_date": None}
    apps = [app(i, 50 + 11 * i, i % 3 == 0) for i in range(30)] + [app(100, 20, True), app(101, 10, False)]
    s = _run(leases + apps, hist + recent)["plans"]["2 BR Renovated"]
    assert s["raw_adj_pct"] < 0
    assert s["traffic_ratio"] < 1
    assert "short on traffic" in s["diagnosis"]
    assert s["cut_share_kept"] < 1 and s["adj_pct"] > s["raw_adj_pct"]


def test_slow_plan_with_traffic_but_no_applications_takes_full_cut():
    leases = [_current(f"a{i}", "1 BR Renovated") for i in range(10)] + [_current(f"b{i}", "2 BR Renovated") for i in range(6)]
    # History: applications at a normal rate; recent: lots of leads, no applications.
    hist = _leads(4, 52, 2, start_id=100000)
    hist = [dict(l, created_on=(date.fromisoformat(l["created_on"]) - timedelta(days=42)).isoformat()) for l in hist]
    apps = [{"lease_id": f"H{i}", "status_id": 6, "interval_type": "Application", "unit_id": f"b{i % 10}",
             "floorplan": "2 BR Renovated", "application_date": (TODAY - timedelta(days=60 + 9 * i)).isoformat(),
             "signed_date": (TODAY - timedelta(days=58 + 9 * i)).isoformat(), "lease_start": None, "lease_end": None,
             "move_in_date": None} for i in range(30)]
    s = _run(leases + apps, hist + _leads(8, 6, 2))["plans"]["2 BR Renovated"]
    assert s["raw_adj_pct"] < 0 and s["cut_share_kept"] == 1.0
    assert "not applying" in s["diagnosis"]


def test_fast_plan_gets_a_raise_within_the_cap():
    leases = [_current(f"a{i}", "1 BR Renovated") for i in range(8)]
    new = [{"lease_id": f"N{i}", "status_id": 3, "interval_type": "Application", "unit_id": f"b{i}",
            "floorplan": "2 BR Renovated", "application_date": (TODAY - timedelta(days=5 + i)).isoformat(),
            "signed_date": (TODAY - timedelta(days=3 + i)).isoformat(), "lease_start": "2027-01-01",
            "lease_end": "2027-12-31", "move_in_date": None} for i in range(9)]
    s = _run(leases + new, _leads(5, 6, 2))["plans"]["2 BR Renovated"]
    assert 0 < s["adj_pct"] <= CFG.section("funnel")["max_adjust_pct"]
