import json

from kl_pricing.entrata import normalize_leases, normalize_specials

RAW_LEASE = {
    "id": "1", "leaseStatusTypeId": "4", "leaseIntervalStatus": "Current", "leaseIntervalId": "9",
    "unitId": "100", "unitNumberSpace": "01A", "floorPlanId": "7", "floorPlanName": "Whitley",
    "isMonthToMonth": 0,
    "leaseIntervals": {"leaseInterval": [{"id": "9", "startDate": "2026-12-12", "endDate": "2028-02-11",
                                           "leaseIntervalTypeName": "Application"}]},
    "customers": {"customer": [{"firstName": "Jane", "lastName": "Doe", "email": "jane@example.com",
                                "phone": {"phoneNumber": "5555550100"}}]},
    "pets": {"pet": [{"name": "Rex"}]},
    "scheduledCharges": {"scheduledCharge": [
        {"chargeCode": "Rent", "amount": "2289.00", "frequency": "Monthly"},
        {"chargeCode": "Leasing Concessions", "amount": "-2289.00", "frequency": "One-Time"},
        {"chargeCode": "Leasing Concessions", "amount": "-2289.00", "frequency": "One-Time"},
        {"chargeCode": "Amenity Fee", "amount": "69.00", "frequency": "Monthly"},
    ]},
    "leaseActivities": {"leasesActivity": [
        {"date": "2026-12-02", "eventType": "Application"},
        {"date": "2026-12-03", "eventType": "LeaseSigned"},
    ]},
}


def test_leases_strip_personal_data():
    rows = normalize_leases([RAW_LEASE])
    blob = json.dumps(rows)
    for secret in ("Jane", "Doe", "example.com", "5555550100", "Rex"):
        assert secret not in blob
    r = rows[0]
    assert r["rent"] == 2289.0
    assert r["concession_total"] == 4578.0
    assert r["other_monthly_charges"] == 69.0
    assert r["term_months"] == 14
    assert r["signed_date"] == "2026-12-03"
    assert r["status"] == "Current"


def test_specials_parse_months_free():
    res = {"PhysicalProperty": {"Property": {"Concession": [
        {"@attributes": {"Active": 1}, "DescriptionHeader": "Two Months free", "DescriptionBody": "", "Value": "0"}]}}}
    s = normalize_specials(res)[0]
    assert s["active"] and abs(s["weeks_free"] - 8.67) < 0.01
