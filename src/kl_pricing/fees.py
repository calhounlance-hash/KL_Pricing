"""Fees and other charges: ours, the comps', what they cost and what they are worth (LC 2026-12-19).

Fees stay roughly stable and are not priced dynamically. They matter because:
- residents pay us more than rent each month (pest, trash, tech, pet rent...), so
  revenue and the renter's total monthly cost both include them;
- comps charge different fees, so comps are compared on total monthly cost; and
- only monthly fees enter the weekly pricing; one-time fees (application, admin,
  pet fees, deposits) are tracked and compared but never touch rent (LC 2026-12-19);
- some fees buy something real (internet, water, trash pickup) and some buy
  nothing, so leveling credits the value of required services, not just their price.

Schedules: ``config/fees/<key>.toml`` for the subject and ``[comps.<id>.fees.<fee>]``
in ``config/comp_sets/<key>.toml`` for each comp. One fee::

    [fees.internet]
    label = "Internet"
    category = "internet"   # application admin amenity internet tech pest trash valet_trash landscaping
                            # water electric utility_admin pet_fee pet_rent parking storage insurance other
    frequency = "monthly"   # monthly | one_time
    amount = 75
    per = "unit"            # unit | applicant | pet
    required = true         # every resident pays it (vs optional, like pet rent)
    included_in_rent = false  # the property's quoted rent already contains it
    value_usd = 60          # what the renter would otherwise pay for it (0 = buys nothing they'd buy)
    advertised = true       # shown in the property's public pricing
    entrata_charge_code = "Internet"
    source = "apartments.com 2026-12-19"

Value credited in leveling: utilities that pass through usage (water, sewer,
electric) count at their full amount; other services at ``value_usd x value_share``.
"""
from __future__ import annotations

import tomllib
from collections import defaultdict
from pathlib import Path
from statistics import median

from .config import CONFIG_DIR, Config

PASS_THROUGH = {"water", "electric", "utility"}
NOT_FEES = ("bad debt", "concession", "deposit", "write off", "write-off")


def load_subject_fees(key: str, config_dir: Path = CONFIG_DIR) -> dict:
    path = config_dir / "fees" / f"{key}.toml"
    if not path.exists():
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f).get("fees", {})


def credited_value(fee: dict, fc: dict) -> float:
    if fee.get("frequency", "monthly") != "monthly" or not fee.get("required"):
        return 0.0
    amt = float(fee.get("amount") or 0)
    if fee.get("category") in PASS_THROUGH:
        return amt
    return float(fee.get("value_usd", 0) or 0) * fc["value_share"]


def summarize(fees: dict, fc: dict) -> dict:
    """Totals for one fee schedule (ours or a comp's)."""
    req_m = [f for f in fees.values() if f.get("required") and f.get("frequency", "monthly") == "monthly"]
    req_once = [f for f in fees.values() if f.get("required") and f.get("frequency") == "one_time"]
    utilities = sum(float(f.get("amount") or 0) for f in req_m if f.get("category") in PASS_THROUGH)
    outside = sum(float(f.get("amount") or 0) for f in req_m if not f.get("included_in_rent"))
    inside = sum(float(f.get("amount") or 0) for f in req_m if f.get("included_in_rent"))
    once = sum(float(f.get("amount") or 0) for f in req_once)
    value = sum(credited_value(f, fc) for f in fees.values())
    pet = {c: sum(float(f.get("amount") or 0) for f in fees.values() if f.get("category") == c)
           for c in ("pet_fee", "pet_rent", "pet_deposit")}
    return {
        "required_monthly": round(outside + inside, 2),
        "required_monthly_outside_rent": round(outside, 2),
        "required_monthly_ex_utilities": round(outside + inside - utilities, 2),
        "required_monthly_in_rent": round(inside, 2),
        "required_one_time": round(once, 2),
        "credited_value": round(value, 2),
        "net_monthly_fee_cost": round(outside + inside - value, 2),
        "pet_fee": pet["pet_fee"], "pet_rent": pet["pet_rent"],
        "unadvertised_required": [f.get("label", k) for k, f in fees.items()
                                  if f.get("required") and f.get("advertised") is False],
        "known": bool(fees),
    }


def comp_fee_value(meta: dict, survey_fees: float, fc: dict) -> tuple[float, str]:
    """Credited value of a comp's required monthly fees, from its schedule or assumed."""
    fees = meta.get("fees") or {}
    if fees:
        return summarize(fees, fc)["credited_value"], "itemized"
    return round(survey_fees * fc["unknown_fee_value_share"], 2), "assumed"


def subject_fee_total(cfg: Config, in_rent: float, leveling: dict | None) -> float:
    """All required monthly fees on top of our base rent.

    ``in_rent`` is what Entrata's quoted rent already includes. With a fee schedule, add the required fees
    billed outside the rent. Without one, the configured figure and Entrata's may describe the same fee, so the
    larger one counts, never both.
    """
    if leveling:
        return in_rent + leveling["outside_rent"]
    return max(in_rent, float(cfg.section("subject_features").get("required_monthly_fees", 0) or 0))


def subject_leveling(cfg: Config) -> dict | None:
    """What leveling needs about our own fees, or None to keep the old fee rule."""
    fc = cfg.section("fees")
    if not fc.get("enabled") or not fc.get("value_leveling"):
        return None
    fees = load_subject_fees(cfg.key)
    if not fees:
        return None
    s = summarize(fees, fc)
    return {"outside_rent": s["required_monthly_outside_rent"], "value": s["credited_value"]}


def observed_charges(leases: list[dict], snapshot_charges: list[dict] | None = None) -> list[dict]:
    """Monthly non-rent charges actually billed on current leases, by charge code.

    Uses each lease's ``monthly_charges`` (code -> amount) when the snapshot has it,
    otherwise ``snapshot_charges`` (rows from a charges summary pull).
    """
    if snapshot_charges:
        return [r for r in snapshot_charges if not any(w in r["charge_code"].lower() for w in NOT_FEES)]
    cur = [l for l in leases if l.get("status_id") in (4, 5) and l.get("monthly_charges") is not None]
    if not cur:
        return []
    amounts: dict[str, list[float]] = defaultdict(list)
    for l in cur:
        for code, amt in (l.get("monthly_charges") or {}).items():
            amounts[code].append(float(amt))
    return charge_rows(amounts, len(cur))


def charge_rows(amounts: dict[str, list[float]], n_leases: int) -> list[dict]:
    rows = []
    for code, a in sorted(amounts.items(), key=lambda kv: -sum(kv[1])):
        if any(w in code.lower() for w in NOT_FEES):
            continue
        rows.append({"charge_code": code, "leases": len(a), "share_of_leases": round(len(a) / n_leases, 3),
                     "typical_amount": median(a), "monthly_total": round(sum(a), 2),
                     "per_occupied_unit": round(sum(a) / n_leases, 2)})
    return rows


def fee_report(cfg: Config, comp_set: dict, leases: list[dict], survey_rows: list[dict] | None = None,
               snapshot_charges: list[dict] | None = None) -> dict:
    """Our fees vs each comp's, the value side, and what residents actually pay us beyond rent."""
    fc = cfg.section("fees")
    ours = load_subject_fees(cfg.key)
    sub = summarize(ours, fc)
    survey_fees: dict[str, float] = {}
    for r in survey_rows or []:
        try:
            survey_fees.setdefault(r["comp"], float(r["required_monthly_fees"]))
        except (TypeError, ValueError, KeyError):
            pass
    comps = []
    for cid, meta in comp_set.items():
        if meta.get("status") != "active":
            continue
        s = summarize(meta.get("fees") or {}, fc)
        sf = survey_fees.get(cid)
        if not s["known"]:
            if sf is None and any(r.get("comp") == cid and r.get("rent_basis") == "total" for r in survey_rows or []):
                sf = float(cfg.section("compset").get("assumed_fees_if_unknown", 0))
                s["fees_assumed"] = True
            s["required_monthly"] = sf
            s["required_monthly_ex_utilities"] = sf
            s["credited_value"] = round((sf or 0) * fc["unknown_fee_value_share"], 2)
        comps.append({"comp": cid, "name": meta.get("name", cid), **s, "survey_monthly_fees": sf,
                      "itemized": s["known"]})
    lines = []
    for who, fees in [("subject", ours)] + [(c, comp_set[c].get("fees") or {}) for c in comp_set
                                             if comp_set[c].get("status") == "active"]:
        for fid, f in fees.items():
            lines.append({"property": who, "fee": fid, "label": f.get("label", fid), "category": f.get("category"),
                          "frequency": f.get("frequency", "monthly"), "amount": f.get("amount"), "per": f.get("per", "unit"),
                          "required": f.get("required", False), "included_in_rent": f.get("included_in_rent", False),
                          "value_usd": f.get("value_usd"), "credited_value": round(credited_value(f, fc), 2),
                          "advertised": f.get("advertised"), "source": f.get("source", "")})
    obs = observed_charges(leases, snapshot_charges)
    known = [c for c in comps if c["required_monthly"] is not None]
    med = lambda k: round(median([c[k] for c in known]), 2) if known else None
    flags = []
    if sub["known"]:
        cm = med("required_monthly_ex_utilities")
        if cm is not None and sub["required_monthly_ex_utilities"] > cm * 1.25 + 10:
            flags.append(f"Our required monthly fees, utilities aside (${sub['required_monthly_ex_utilities']:,.0f}), "
                         f"are well above the comp median (${cm:,.0f}).")
        zero = [f.get("label", k) for k, f in ours.items() if f.get("required") and f.get("frequency", "monthly") == "monthly"
                and not f.get("value_usd") and not f.get("valued_elsewhere") and f.get("category") not in PASS_THROUGH]
        if zero:
            flags.append("Required monthly fees with no stated value to the resident: " + ", ".join(zero)
                         + ". These draw junk-fee scrutiny and should say what they pay for.")
        if sub["unadvertised_required"]:
            flags.append("Required fees not shown in our public pricing: " + ", ".join(sub["unadvertised_required"])
                         + ". Show total monthly price (FTC and 27 state AGs are pushing this; Greystar settled for $24M in Dec 2025).")
        listed = {str(f.get("entrata_charge_code", "")).lower() for f in ours.values()}
        missing = [r["charge_code"] for r in obs if r["charge_code"].lower() not in listed and r["share_of_leases"] >= 0.25]
        if missing:
            flags.append("Billed on 25%+ of leases but missing from the fee schedule: " + ", ".join(missing) + ".")
    monthly = [l for l in lines if l["frequency"] == "monthly"]
    one_time = [l for l in lines if l["frequency"] != "monthly"]
    return {"subject": sub, "comps": comps, "lines": lines, "monthly_lines": monthly, "one_time_lines": one_time, "observed": obs, "flags": flags,
            "comp_median_required_monthly": med("required_monthly"),
            "comp_median_required_monthly_ex_utilities": med("required_monthly_ex_utilities"),
            "other_income_per_occupied_unit": round(sum(r["per_occupied_unit"] for r in obs), 2) if obs else None}
