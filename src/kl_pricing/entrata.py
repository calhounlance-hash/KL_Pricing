"""Entrata read-only API client and normalizers.

The API key is never handled here: the environment's egress proxy injects the
``X-Api-Key`` header for ``apis.entrata.com``.

Lease responses include resident names, phone numbers, emails, emergency
contacts and pets. ``normalize_leases`` keeps only pricing-relevant,
non-personal fields, and raw lease responses are never written to the repo.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Iterable

import requests

from .specials import parse_special, special_text

BASE_URL = "https://apis.entrata.com/ext/orgs/{org}/v1/{service}"
DEFAULT_ORG = "homerivergroup"

LEASE_STATUS = {1: "Applicant", 2: "Cancelled", 3: "Future", 4: "Current", 5: "Notice", 6: "Past"}
# Pulled in groups because one getLeases answer stops at 500 leases.
LEASE_STATUS_GROUPS = ("4,5", "3", "1", "2", "6")
# Entrata lead event types (getLeadPickLists): 9 Onsite Visit (walk-in), 17 Scheduled Appointment, 78 Tour.
TOUR_EVENT_TYPES = (9, 17, 78)


class EntrataError(RuntimeError):
    pass


class EntrataClient:
    def __init__(self, org: str = DEFAULT_ORG, session: requests.Session | None = None, timeout: int = 120):
        self.org = org
        self.session = session or requests.Session()
        self.timeout = timeout

    def call(self, service: str, method: str, params: dict[str, Any], version: str = "r1") -> dict:
        body = {
            "auth": {"type": "apikey"},
            "requestId": "1",
            "method": {"name": method, "version": version, "params": params},
        }
        resp = self.session.post(
            BASE_URL.format(org=self.org, service=service),
            json=body,
            headers={"Content-Type": "application/json"},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise EntrataError(f"{service}.{method}: HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        r = data.get("response", {})
        if "error" in r:
            raise EntrataError(f"{service}.{method}: {r['error']}")
        return r.get("result", {})

    # Fetchers ---------------------------------------------------------------
    def property_units(self, property_id: int) -> dict:
        return self.call("propertyunits", "getPropertyUnits", {"propertyIds": str(property_id)})

    def availability_and_pricing(self, property_id: int) -> dict:
        return self.call("propertyunits", "getUnitsAvailabilityAndPricing", {"propertyId": str(property_id)})

    def specials(self, property_id: int) -> dict:
        return self.call("propertyunits", "getSpecials", {"propertyId": str(property_id)})

    def leases(self, property_id: int) -> list[dict]:
        out: list[dict] = []
        for group in LEASE_STATUS_GROUPS:
            res = self.call("leases", "getLeases", {"propertyId": str(property_id), "leaseStatusTypeIds": group})
            batch = _as_list((res.get("leases") or {}).get("lease"))
            if len(batch) >= 500:
                raise EntrataError(f"getLeases returned {len(batch)} leases for status {group}: results were cut off")
            out.extend(batch)
        return out

    def leads(self, property_id: int, from_date: date, to_date: date) -> list[dict]:
        """Guest cards and applications created between two dates (raw; contains PII)."""
        res = self.call("leads", "getLeads", {"propertyId": str(property_id),
                                              "fromDate": f"{from_date:%m/%d/%Y}", "toDate": f"{to_date:%m/%d/%Y}"})
        groups = _as_list(res.get("prospects"))
        out: list[dict] = []
        for g in groups:
            out.extend(_as_list(g.get("prospect") if isinstance(g, dict) else None))
        if len(out) >= 500:
            raise EntrataError(f"getLeads returned {len(out)} leads for {from_date}..{to_date}: results were cut off")
        return out

    def lead_events(self, property_id: int, from_date: date, to_date: date,
                    type_ids: Iterable[int] = TOUR_EVENT_TYPES) -> list[dict]:
        """Lead events (tours, appointments, walk-ins) dated between two days (raw; has agent names).

        getLeadEvents ignores fromDate/toDate; eventDateFrom/eventDateTo filter by event date.
        One answer stops at 500 prospects, so callers pull one month at a time.
        """
        res = self.call("leads", "getLeadEvents", {
            "propertyId": str(property_id), "eventTypeIds": ",".join(str(t) for t in type_ids),
            "eventDateFrom": f"{from_date:%m/%d/%Y}", "eventDateTo": f"{to_date:%m/%d/%Y}"})
        pros = _as_list((res.get("prospects") or {}).get("prospect"))
        if len(pros) >= 500:
            raise EntrataError(f"getLeadEvents returned {len(pros)} prospects for {from_date}..{to_date}: results were cut off")
        return pros


# Helpers --------------------------------------------------------------------

def _as_list(x: Any) -> list:
    if x is None:
        return []
    if isinstance(x, list):
        return x
    if isinstance(x, dict):
        return [x]
    return []


def _money(x: Any) -> float | None:
    if x in (None, ""):
        return None
    try:
        return float(str(x).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _mdy(s: str | None) -> str | None:
    """'10/29/2026' -> '2026-10-29'."""
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def _term_months(s: str | None) -> int | None:
    if not s:
        return None
    m = re.match(r"\s*(\d+)", s)
    return int(m.group(1)) if m else None


# Normalizers ----------------------------------------------------------------

def normalize_units(units_result: dict) -> list[dict]:
    """One row per unit space with status, asking rent and the full term-rent grid."""
    rows: list[dict] = []
    for prop in _as_list((units_result.get("properties") or {}).get("property")):
        for unit in _as_list((prop.get("units") or {}).get("unit")):
            amenities = [a.get("name") for space in _as_list((unit.get("unitSpaces") or {}).get("unitSpace"))
                         for a in _as_list((space.get("amenities") or {}).get("amenity"))]
            for space in _as_list((unit.get("unitSpaces") or {}).get("unitSpace")):
                term_rents, term_base = {}, {}
                for tr in _as_list((space.get("rent") or {}).get("termRent")):
                    t = _term_months(tr.get("leaseTerm"))
                    if t is not None:
                        term_rents[t] = _money(tr.get("rent"))
                        term_base[t] = _money(tr.get("baseRent"))
                rows.append({
                    "property_id": prop.get("propertyId"),
                    "unit_id": unit.get("id"),
                    "unit_space_id": space.get("unitSpaceId"),
                    "unit_number": space.get("unitNumber") or unit.get("unitNumber"),
                    "building": unit.get("buildingName"),
                    "floorplan_id": unit.get("floorPlanId"),
                    "floorplan": unit.get("floorplanName"),
                    "bedrooms": unit.get("numberOfBedrooms"),
                    "bathrooms": unit.get("numberOfBathrooms"),
                    "sqft": unit.get("SquareFeet"),
                    "status": space.get("availabilityStatus"),
                    "available_date": _mdy(space.get("availableDate")),
                    "asking_rent": _money(space.get("effectiveRent")),
                    "rent_12mo": term_rents.get(12),
                    "term_rents": term_rents,
                    "base_rent_12mo": term_base.get(12),
                    "required_fees": _fees_in_rent(term_rents, term_base),
                    "web_visible": space.get("webVisible"),
                    "amenities": sorted(set(a for a in amenities if a)),
                })
    return rows


def _fees_in_rent(term_rents: dict, term_base: dict) -> float | None:
    """Required monthly fees inside Entrata's ``rent`` (rent minus baseRent); None when base rent isn't given."""
    for t in sorted(term_rents, key=lambda t: t != 12):
        if term_rents[t] and term_base.get(t):
            return round(term_rents[t] - term_base[t], 2)
    return None


def unit_fees(u: dict) -> float | None:
    return u.get("required_fees")


def unit_base_rent(u: dict) -> float | None:
    """Asking base rent. Snapshots saved before base rent was kept fall back to the total."""
    if u.get("base_rent_12mo"):
        return u["base_rent_12mo"]
    total = u.get("rent_12mo") or u.get("asking_rent")
    return total - (unit_fees(u) or 0.0) if total else None


def normalize_floorplans(avail_result: dict) -> list[dict]:
    rows = []
    for prop in _as_list((avail_result.get("Properties") or {}).get("Property")):
        for fp in _as_list((prop.get("Floorplans") or {}).get("Floorplan")):
            rooms = {r.get("@attributes", {}).get("RoomType"): r.get("Count") for r in _as_list(fp.get("Room"))}
            sq = (fp.get("SquareFeet") or {}).get("@attributes", {})
            mr = (fp.get("MarketRent") or {}).get("@attributes", {})
            rows.append({
                "floorplan_id": (fp.get("Identification") or {}).get("IDValue"),
                "floorplan": fp.get("Name"),
                "unit_count": int(fp.get("UnitCount") or 0),
                "units_available": int(fp.get("UnitsAvailable") or 0),
                "bedrooms": rooms.get("Bedroom"),
                "bathrooms": rooms.get("Bathroom"),
                "sqft": sq.get("Max"),
                "market_rent_min": _money(mr.get("Min")),
                "market_rent_max": _money(mr.get("Max")),
            })
    return rows


def normalize_specials(specials_result: dict) -> list[dict]:
    """Concessions with weeks free, required lease term, end date and limits read from the text."""
    prop = ((specials_result.get("PhysicalProperty") or {}).get("Property")) or {}
    out = []
    for c in _as_list(prop.get("Concession")):
        row = {
            "active": bool((c.get("@attributes") or {}).get("Active")),
            "header": c.get("DescriptionHeader"),
            "body": c.get("DescriptionBody"),
            "footer": c.get("DescriptionFooter"),
            "recipients": c.get("RecipientTypes"),
            "value": _money(c.get("Value")),
        }
        out.append({**row, **parse_special(special_text(row))})
    return out


def _activity_dates(lease: dict) -> dict[str, str]:
    acts = (lease.get("leaseActivities") or {}).get("leasesActivity")
    out: dict[str, str] = {}
    for a in _as_list(acts):
        et, d = a.get("eventType"), a.get("date")
        if et and d and et not in out:
            out[et] = d
    return out


def normalize_leases(leases: Iterable[dict]) -> list[dict]:
    """Strip every personal field. Keeps ids, unit, dates, rent and concessions only."""
    rows = []
    for l in leases:
        acts = _activity_dates(l)
        intervals = _as_list((l.get("leaseIntervals") or {}).get("leaseInterval"))
        cur = next((i for i in intervals if str(i.get("id")) == str(l.get("leaseIntervalId"))), intervals[-1] if intervals else {})
        charges = _as_list((l.get("scheduledCharges") or {}).get("scheduledCharge"))
        rent = sum(_money(c.get("amount")) or 0 for c in charges
                   if (c.get("chargeCode") or "").lower() == "rent" and (c.get("frequency") or "").lower() == "monthly")
        concession_total = -sum(_money(c.get("amount")) or 0 for c in charges
                                if "concession" in (c.get("chargeCode") or "").lower())
        other_monthly = sum(_money(c.get("amount")) or 0 for c in charges
                            if (c.get("chargeCode") or "").lower() != "rent"
                            and (c.get("frequency") or "").lower() == "monthly"
                            and (_money(c.get("amount")) or 0) > 0)
        monthly: dict[str, float] = {}
        for c in charges:
            code, amt = c.get("chargeCode") or "", _money(c.get("amount")) or 0
            if code.lower() != "rent" and (c.get("frequency") or "").lower() == "monthly" and amt > 0:
                monthly[code] = monthly.get(code, 0.0) + amt
        start, end = cur.get("startDate") or acts.get("Lease From"), cur.get("endDate") or acts.get("Lease To")
        term = None
        if start and end:
            s, e = date.fromisoformat(start), date.fromisoformat(end)
            term = round(((e - s).days + 1) / 30.44)
        status_id = int(l.get("leaseStatusTypeId") or 0)
        rows.append({
            "lease_id": l.get("id"),
            "status_id": status_id,
            "status": LEASE_STATUS.get(status_id, l.get("leaseIntervalStatus")),
            "interval_type": cur.get("leaseIntervalTypeName"),
            "unit_id": l.get("unitId"),
            "unit_number": l.get("unitNumberSpace"),
            "floorplan_id": l.get("floorPlanId"),
            "floorplan": l.get("floorPlanName"),
            "application_date": acts.get("Application"),
            "signed_date": acts.get("LeaseSigned"),
            "lease_start": start,
            "lease_end": end,
            "move_in_date": acts.get("Actual Move In"),
            "notice_date": acts.get("Move Out Notice Given") or acts.get("Notice"),
            "move_out_date": acts.get("Actual Move Out") or acts.get("Move Out"),
            "term_months": term,
            "rent": rent or None,
            "concession_total": concession_total or 0.0,
            "other_monthly_charges": other_monthly or 0.0,
            "monthly_charges": monthly,
            "is_month_to_month": int(l.get("isMonthToMonth") or 0),
        })
    return rows


def normalize_leads(leads: Iterable[dict]) -> list[dict]:
    """Traffic only: no names, phones, emails or addresses are kept."""
    rows = []
    for l in leads:
        pref = l.get("customerPreferences")
        if isinstance(pref, list):
            pref = pref[0] if pref else {}
        pref = pref or {}
        lease = l.get("lease")
        if isinstance(lease, list):
            lease = lease[0] if lease else {}
        lease = lease or {}
        created = (l.get("createdOn") or "")[:10]
        term = pref.get("desiredLeaseTerms")
        unit = pref.get("desiredUnit") or {}
        beds = pref.get("desiredNumBedrooms") or unit.get("unitBedrooms")
        rows.append({
            "application_id": str(l["applicationId"]) if l.get("applicationId") is not None else None,
            "created_on": created or None,
            "status": l.get("status"),
            "lead_source": l.get("leadSource"),
            "desired_term_months": int(term) if str(term or "").isdigit() else None,
            "target_move_in": _mdy(pref.get("targetMoveInDate")) if pref.get("targetMoveInDate") else None,
            "desired_floorplan": pref.get("desiredFloorplan"),
            "desired_floorplan_id": unit.get("floorplanId"),
            "desired_unit_space_id": unit.get("unitSpaceId"),
            "desired_bedrooms": int(float(beds)) if str(beds or "").replace(".", "", 1).isdigit() else None,
            "lease_id": lease.get("leaseId"),
            "lease_from": _mdy(lease.get("leaseFromDate")) if lease.get("leaseFromDate") else None,
            "lease_to": _mdy(lease.get("leaseToDate")) if lease.get("leaseToDate") else None,
        })
    return rows


SELF_GUIDED_RE = re.compile(r"self[- ]guided", re.I)


def normalize_lead_events(prospects: Iterable[dict]) -> list[dict]:
    """Tour and appointment events without agent names, comments or free text.

    eventReason names the leasing agent, so only a self-guided flag is taken from it.
    """
    rows = []
    for p in prospects:
        for e in _as_list((p.get("events") or {}).get("event")):
            spaces = e.get("unitSpaceIds")
            if isinstance(spaces, (int, str)):
                spaces = [s for s in str(spaces).split(",") if s.strip()]
            rows.append({
                "application_id": str(p["applicationId"]) if p.get("applicationId") is not None else None,
                "event_id": e.get("eventId"),
                "type_id": int(e.get("typeId") or 0),
                "type": e.get("type"),
                "subtype_id": e.get("subtypeId"),
                "date": (e.get("date") or "")[:10] or None,
                "appointment_date": (e.get("appointmentDate") or "")[:10] or None,
                "result": e.get("eventResult"),
                "self_guided": bool(SELF_GUIDED_RE.search(str(e.get("eventReason") or ""))),
                "unit_space_ids": [str(x) for x in (spaces or [])],
                "lease_id": e.get("leaseId"),
            })
    return rows
