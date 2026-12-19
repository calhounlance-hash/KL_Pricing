"""Tracked comp sets priced from public website surveys.

A comp set (config/comp_sets/<key>.toml) lists the properties we track for a
subject, with their status and features. A survey (data/comp_surveys/<key>/
<date>.csv) records what each comp's own public website or listing shows on a
given day: plan, size, quoted rent (base or total monthly price), required
fees, concession and availability. Licensed data such as CoStar is used only
to identify comps and their physical facts, never for rents or concessions.
"""
from __future__ import annotations

import csv
import tomllib
from datetime import date
from pathlib import Path

from .comps import Comp
from .fees import comp_fee_value
from .config import CONFIG_DIR, DATA_DIR, Config

FEATURE_KEYS = ("pool", "clubhouse", "fitness", "dog_park", "outdoor_kitchen", "controlled_access",
                "coworking", "private_yard", "smart_home", "washer_dryer", "townhome", "utilities_included")


def load_comp_set(key: str, config_dir: Path = CONFIG_DIR) -> dict:
    path = config_dir / "comp_sets" / f"{key}.toml"
    if not path.exists():
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f).get("comps", {})


def latest_survey(key: str, today: date, max_age_days: int, data_dir: Path = DATA_DIR) -> tuple[Path | None, list[dict]]:
    root = data_dir / "comp_surveys" / key
    files = sorted(root.glob("*.csv")) if root.exists() else []
    files = [f for f in files if date.fromisoformat(f.stem) <= today]
    if not files:
        return None, []
    f = files[-1]
    if (today - date.fromisoformat(f.stem)).days > max_age_days:
        return f, []
    with f.open() as fh:
        return f, list(csv.DictReader(fh))


def _num(x, default=None):
    try:
        return float(x) if x not in (None, "") else default
    except ValueError:
        return default


def survey_comps(cfg: Config, today: date, data_dir: Path = DATA_DIR, config_dir: Path = CONFIG_DIR) -> tuple[list[Comp], dict]:
    """Survey rows of active comps, as Comps whose rent is total monthly effective cost."""
    cs = cfg.section("compset")
    comp_set = load_comp_set(cfg.key, config_dir)
    path, rows = latest_survey(cfg.key, today, cs.get("max_survey_age_days", 21), data_dir)
    info = {"survey": path.name if path else None, "comp_set": comp_set, "used": [], "skipped": []}
    out: list[Comp] = []
    assumed_weeks = assumed_concession_weeks(rows, comp_set, cs)
    fc = cfg.section("fees")
    info["assumed_concession_weeks"] = assumed_weeks
    info["assumed_concession"] = []
    for r in rows:
        meta = comp_set.get(r["comp"])
        if not meta or meta.get("status") != "active":
            info["skipped"].append(f"{r['comp']} {r['plan']}: comp is {meta.get('status') if meta else 'not in comp set'}")
            continue
        quoted = _num(r["quoted_rent"])
        if not quoted:
            info["skipped"].append(f"{r['comp']} {r['plan']}: no public rent")
            continue
        fees = _num(r.get("required_monthly_fees"))
        if fees is None:
            fees = cs.get("assumed_fees_if_unknown", 0) if r["rent_basis"] == "total" else 0.0
        base = quoted - fees if r["rent_basis"] == "total" else quoted
        weeks = _num(r.get("concession_weeks"))
        assumed = False
        if weeks is None:  # blank = comp posts no special publicly
            weeks, assumed = assumed_weeks, assumed_weeks > 0
            if assumed:
                info["assumed_concession"].append(f"{r['comp']} {r['plan']}: {weeks:g} wks assumed")
        total_effective = base * (1 - weeks / 52) + fees
        fv, fv_basis = 0.0, ""
        if fc.get("enabled") and fc.get("value_leveling"):
            fv, fv_basis = comp_fee_value(meta, fees, fc)
        out.append(Comp(
            id=f"survey:{r['comp']}:{r['plan']}", address=f"{meta.get('name', r['comp'])} - {r['plan']}",
            property_type="Survey", status="Active", bedrooms=_num(r["beds"]), bathrooms=_num(r["baths"]),
            sqft=_num(r["sqft"]), rent=round(total_effective, 2), year_built=meta.get("year_built"),
            days_on_market=None, removed_date=None, distance_mi=meta.get("distance_mi"), correlation=None,
            source="survey", features=meta.get("features", {}), comp_key=r["comp"],
            base_rent=base, fees=fees, concession_weeks=weeks, concession_assumed=assumed,
            fee_value=fv, fee_value_basis=fv_basis))
        info["used"].append(f"{r['comp']} {r['plan']}")
    return out, info


def assumed_concession_weeks(rows: list[dict], comp_set: dict, cs: dict) -> float:
    """Weeks to assume for a comp that posts no special, when other active comps post one.

    LC (2026-12-18): if the other comps are offering concessions, assume a comp
    with no public special is too. Uses the median public special of the other
    active comps (one value per comp), times ``assumed_concession_share``, capped.
    """
    if not cs.get("assume_concession_when_unposted", False):
        return 0.0
    per_comp: dict[str, float] = {}
    for r in rows:
        meta = comp_set.get(r["comp"]) or {}
        w = _num(r.get("concession_weeks"))
        if meta.get("status") == "active" and w is not None:
            per_comp[r["comp"]] = max(per_comp.get(r["comp"], 0.0), w)
    offering = sorted(w for w in per_comp.values() if w > 0)
    if len(offering) < cs.get("min_comps_offering", 1) or len(offering) * 2 < len(per_comp):
        return 0.0  # most comps with known specials offer none
    mid = len(offering) // 2
    med = offering[mid] if len(offering) % 2 else (offering[mid - 1] + offering[mid]) / 2
    w = med * cs.get("assumed_concession_share", 1.0)
    return round(min(w, cs.get("assumed_concession_max_weeks", 8.0)), 1)


def compset_streets(comp_set: dict) -> set[str]:
    """Street lines of tracked comps, so RentCast listings of the same community can be dropped."""
    return {m["address"].split(",")[0].strip().lower() for m in comp_set.values() if m.get("address")}
