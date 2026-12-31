"""Keep pricing on the same page as advertised rents: loss-leader tags and the ad check (LC 2026-12-31).

A loss leader is a unit Entrata tags with an amenity named in ``[loss_leader].entrata_amenity_names``.
That tag is the only source: a low price alone never makes a unit a loss leader here, it is only flagged.
Take the tag off in Entrata and the unit goes back to regular pricing on the next run.

Advertised prices come from data/ad_checks/<key>/<date>.csv (columns floorplan, advertised_rent,
advertised_fees, source). ``advertised_fees`` is how much of the ad price is required fees; blank means the
same fees Entrata's rent includes. That folder holds rents, so it stays out of the public repo.
"""
from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from .config import DATA_DIR, Config
from .entrata import _money, unit_base_rent, unit_fees


def is_loss_leader(unit: dict, cfg: Config) -> bool:
    names = {n.strip().lower() for n in cfg.section("loss_leader").get("entrata_amenity_names", [])}
    return any((a or "").strip().lower() in names for a in unit.get("amenities") or [])


def is_marketed(unit: dict) -> bool:
    return "(Available)" in (unit.get("status") or "")


def leader_rows(cfg: Config, plan: str, plan_units: list[dict], plan_rent: float | None) -> list[dict]:
    """Open units tagged as loss leaders, and untagged open units priced well below the plan."""
    gap = cfg.section("loss_leader").get("below_plan_flag_pct", 0.04)
    rows = []
    for u in plan_units:
        base = unit_base_rent(u)
        tagged = is_loss_leader(u, cfg)
        if not is_marketed(u) or not base:
            continue
        disc = 1 - base / plan_rent if plan_rent else 0.0
        if tagged:
            note = "tagged in Entrata, but not priced below the plan" if disc < 0.005 else "price held while tagged in Entrata"
        elif disc >= gap:
            note = "priced below the plan with no loss-leader tag in Entrata: tag it or reprice it"
        else:
            continue
        rows.append({"floorplan": plan, "unit_number": u["unit_number"], "status": u.get("status"), "tagged": tagged,
                     "base_rent": base, "plan_rent": plan_rent, "discount_pct": round(disc, 4),
                     "on_website": u.get("web_visible") in (1, "1", True), "note": note})
    return sorted(rows, key=lambda r: (not r["tagged"], r["base_rent"]))


def load_ads(key: str, today: date, data_dir: Path = DATA_DIR, max_age_days: int = 14) -> tuple[str | None, list[dict]]:
    root = data_dir / "ad_checks" / key
    files = sorted(p for p in root.glob("*.csv") if p.stem <= today.isoformat()) if root.exists() else []
    if not files or (today - date.fromisoformat(files[-1].stem)).days > max_age_days:
        return None, []
    with files[-1].open() as f:
        return files[-1].stem, list(csv.DictReader(f))


def ad_check(cfg: Config, plans: list, units: list[dict], ads: list[dict], ads_date: str | None) -> list[dict]:
    """Per plan: advertised price vs the lowest open unit in Entrata vs today's rent in the module."""
    tol = cfg.section("loss_leader").get("ad_tolerance_usd", 5)
    by = {a["floorplan"]: a for a in ads}
    rows = []
    for p in plans:
        open_units = [u for u in units if u["floorplan"] == p.floorplan and is_marketed(u)
                      and u.get("web_visible") in (1, "1", True) and unit_base_rent(u)]
        low = min(open_units, key=unit_base_rent) if open_units else None
        low_base = unit_base_rent(low) if low else None
        low_fee = (unit_fees(low) or 0.0) if low else 0.0
        a = by.get(p.floorplan) or {}
        ad, ad_fee = _money(a.get("advertised_rent")), _money(a.get("advertised_fees"))
        ad_fee = low_fee if ad_fee is None else ad_fee
        expect = low_base + ad_fee if low_base else None   # like with like: same fees on both sides
        if ad is None:
            note = "no advertised price on file"
        elif expect is None:
            note = "advertised, but no open unit in Entrata"
        elif abs(ad - expect) <= tol:
            note = "matches"
        elif ad > expect:
            note = (f"ad is ${ad - expect:,.0f} above the lowest open unit ({low['unit_number']}"
                    f"{', a loss leader the ad does not show' if is_loss_leader(low, cfg) else ''})")
        else:
            note = f"ad is ${expect - ad:,.0f} below the lowest open unit"
        rows.append({"floorplan": p.floorplan, "ad_date": ads_date, "source": a.get("source", ""), "advertised_rent": ad,
                     "advertised_base": ad - ad_fee if ad else None, "entrata_low_base": low_base,
                     "entrata_low_total": low_base + low_fee if low_base else None,
                     "entrata_low_unit": low["unit_number"] if low else "", "module_current_base": p.current_base,
                     "special_weeks": p.current_concession_weeks, "check": note})
    return rows
