"""Unit amenity premiums: request, establish, track and adjust (LC 2026-12-19).

Registry per property: ``config/unit_amenities/<key>.toml``::

    [premiums.end_unit]
    label = "End unit"
    amount = 25                 # $/month; negative for a discount (backs to road, 1-car garage...)
    status = "proposed"         # proposed | approved | retired
    basis = "why this amount"
    min = 0                     # bounds for suggested changes
    max = 75
    history = [["2026-12-19", "proposed", 25, "starting value"]]

    [units]
    "01A" = ["end_unit", "pond_view"]

    [match]                     # optional: assign from Entrata unit amenities
    one_car_garage = "1 car garage"

- **Request**: ``intake_rows`` writes a sheet of every unit with blank columns the
  site team fills in (end unit, view, floor, parking, finishes...).
- **Establish**: premiums start ``proposed``; only ``approved`` ones move prices,
  proposed ones are shown beside them.
- **Track**: each run writes ``unit_premiums.csv``; the registry keeps a dated
  ``history`` of every value.
- **Adjust**: ``review`` compares premium units with plain units of the same plan
  (lease-up: share leased; stabilized: days on market) and suggests raising a
  premium that leases faster and lowering one that lags. Suggestions are never
  applied on their own.
"""
from __future__ import annotations

import tomllib
from datetime import date
from pathlib import Path
from statistics import median

from .config import CONFIG_DIR, Config


def load_registry(key: str, config_dir: Path = CONFIG_DIR) -> dict:
    path = config_dir / "unit_amenities" / f"{key}.toml"
    if not path.exists():
        return {"premiums": {}, "units": {}, "match": {}}
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    return {"premiums": raw.get("premiums", {}), "units": raw.get("units", {}), "match": raw.get("match", {})}


def unit_tags(reg: dict, unit: dict) -> list[str]:
    tags = list(reg["units"].get(str(unit.get("unit_number")), []))
    ent = {a.lower() for a in unit.get("amenities") or []}
    for pid, name in reg["match"].items():
        if name.lower() in ent and pid not in tags:
            tags.append(pid)
    return [t for t in tags if t in reg["premiums"]]


def unit_premium(reg: dict, unit: dict, statuses: list[str]) -> tuple[float, list[str]]:
    total, parts = 0.0, []
    for t in unit_tags(reg, unit):
        p = reg["premiums"][t]
        if p.get("status") in statuses:
            total += float(p.get("amount", 0))
            parts.append(f"{p.get('label', t)} {float(p.get('amount', 0)):+,.0f}")
    return total, parts


def intake_rows(cfg: Config, units: list[dict], reg: dict) -> list[dict]:
    """Sheet for the site team: one row per unit, blanks to fill in."""
    fields = cfg.section("amenity_premiums")["intake_fields"]
    rows = []
    for u in sorted(units, key=lambda u: (u.get("floorplan") or "", str(u.get("unit_number")))):
        row = {"unit_number": u.get("unit_number"), "building": u.get("building"), "floorplan": u.get("floorplan"),
               "entrata_amenities": "; ".join(u.get("amenities") or []),
               "current_asking_rent": u.get("rent_12mo") or u.get("asking_rent"),
               "registry_premiums": "; ".join(unit_tags(reg, u))}
        row.update({f: "" for f in fields})
        rows.append(row)
    return rows


def implied_spread(units: list[dict], skip: set[str] | frozenset = frozenset()) -> list[dict]:
    """Asking rents that differ inside a plan: premiums already in Entrata rents that no registry explains yet.
    ``skip``: unit ids left out (loss leaders, whose low price would make every other unit look like a premium)."""
    by: dict[str, list[dict]] = {}
    seen = set()
    for u in units:
        if u.get("unit_id") in seen or str(u.get("unit_id")) in skip:
            continue
        seen.add(u.get("unit_id"))
        r = u.get("rent_12mo") or u.get("asking_rent")
        if r:
            by.setdefault(u["floorplan"], []).append(u)
    out = []
    for plan, us in by.items():
        rents = [u.get("rent_12mo") or u.get("asking_rent") for u in us]
        lo = min(rents)
        if max(rents) - lo < 1:
            continue
        for u in us:
            r = u.get("rent_12mo") or u.get("asking_rent")
            if r - lo >= 1:
                out.append({"floorplan": plan, "unit_number": u["unit_number"], "building": u.get("building"), "asking_rent": r,
                            "plan_low": lo, "implied_premium": round(r - lo, 2)})
    return out


def review(cfg: Config, reg: dict, units: list[dict], leased_ids: set[str], stage: str, today: date) -> list[dict]:
    """Suggested premium changes from how premium units lease vs plain units of the same plan."""
    ac = cfg.section("amenity_premiums")
    need = ac["min_units_each_side"]
    out = []
    for pid, p in reg["premiums"].items():
        if p.get("status") == "retired":
            continue
        amount = float(p.get("amount", 0))
        evidence, direction = [], 0
        plans = {u["floorplan"] for u in units if pid in unit_tags(reg, u)}
        for plan in sorted(plans):
            pu = [u for u in units if u["floorplan"] == plan]
            prem = [u for u in pu if pid in unit_tags(reg, u)]
            plain = [u for u in pu if not unit_tags(reg, u)]
            if len(prem) < need or len(plain) < need:
                evidence.append(f"{plan}: {len(prem)} with / {len(plain)} plain units, too few to compare")
                continue
            if stage == "lease_up":
                a = sum(str(u["unit_id"]) in leased_ids for u in prem) / len(prem)
                b = sum(str(u["unit_id"]) in leased_ids for u in plain) / len(plain)
                gap = a - b
                evidence.append(f"{plan}: {a:.0%} of units with it leased vs {b:.0%} plain")
                if gap >= ac["leaseup_share_gap"]:
                    direction += 1
                elif gap <= -ac["leaseup_share_gap"]:
                    direction -= 1
            else:
                def dom(us):
                    ds = [(today - date.fromisoformat(u["available_date"])).days for u in us
                          if str(u["unit_id"]) not in leased_ids and u.get("available_date")
                          and date.fromisoformat(u["available_date"]) <= today]
                    return median(ds) if len(ds) >= 1 else None
                a, b = dom(prem), dom(plain)
                if a is None or b is None:
                    evidence.append(f"{plan}: not enough vacant units on both sides to compare days on market")
                    continue
                evidence.append(f"{plan}: {a:.0f} median days on market with it vs {b:.0f} plain")
                if b - a >= ac["dom_gap_days"]:
                    direction += 1
                elif a - b >= ac["dom_gap_days"]:
                    direction -= 1
        step = max(ac["min_step_usd"], abs(amount) * ac["step_pct"])
        suggested = amount
        if direction > 0:
            suggested = amount + step
        elif direction < 0:
            suggested = amount - step
        lo, hi = p.get("min"), p.get("max")
        if lo is not None:
            suggested = max(float(lo), suggested)
        if hi is not None:
            suggested = min(float(hi), suggested)
        out.append({"premium": pid, "label": p.get("label", pid), "status": p.get("status"), "amount": amount,
                    "units": sum(pid in unit_tags(reg, u) for u in units),
                    "suggested": round(suggested), "change": round(suggested - amount),
                    "evidence": "; ".join(evidence) or "no units tagged yet",
                    "basis": p.get("basis", ""),
                    "last_set": (p.get("history") or [[""]])[-1][0]})
    return out
