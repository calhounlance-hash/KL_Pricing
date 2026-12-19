"""Nightly data pull: Entrata (every run) and RentCast (only when the cache expires).

Writes a dated snapshot per property:

    data/entrata/<key>/<YYYY-MM-DD>/{units,floorplans,leases,specials}.json (+ .csv)
    data/rentcast/cache/*.json   (shared cache, refreshed by TTL)
    data/rentcast/usage.json     (call ledger)

Nothing here schedules itself. See docs/nightly.md for how to run it nightly.
"""
from __future__ import annotations

import calendar
import csv
import json
from datetime import date
from pathlib import Path

from .config import DATA_DIR, Config
from .entrata import (EntrataClient, normalize_floorplans, normalize_lead_events, normalize_leads, normalize_leases,
                      normalize_specials, normalize_units)
from .rentcast import BudgetExceeded, RentCastClient


def snapshot_dir(cfg: Config, day: date, data_dir: Path = DATA_DIR) -> Path:
    return data_dir / "entrata" / cfg.key / day.isoformat()


def latest_snapshot(cfg: Config, data_dir: Path = DATA_DIR) -> Path:
    root = data_dir / "entrata" / cfg.key
    days = sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []
    if not days:
        raise FileNotFoundError(f"No Entrata snapshot for {cfg.key}; run `kl-pricing pull {cfg.key}` first")
    return days[-1]


def _write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("")
        return
    cols = list(rows[0].keys())
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in r.items()})


def _dump(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str) + "\n")


def charges_summary(leases: list[dict]) -> list[dict]:
    """Monthly non-rent charges on current and notice leases, by charge code (no unit or resident detail)."""
    from collections import defaultdict
    from .fees import charge_rows
    cur = [l for l in leases if l.get("status_id") in (4, 5)]
    amounts: dict[str, list[float]] = defaultdict(list)
    for l in cur:
        for code, amt in (l.get("monthly_charges") or {}).items():
            amounts[code].append(float(amt))
    return charge_rows(amounts, len(cur)) if cur else []


def pull_entrata(cfg: Config, client: EntrataClient | None = None, day: date | None = None,
                 data_dir: Path = DATA_DIR) -> Path:
    client = client or EntrataClient()
    day = day or date.today()
    pid = cfg.entrata_property_id
    units = normalize_units(client.property_units(pid))
    floorplans = normalize_floorplans(client.availability_and_pricing(pid))
    specials = normalize_specials(client.specials(pid))
    leases = normalize_leases(client.leases(pid))  # PII stripped here, before anything is written

    out = snapshot_dir(cfg, day, data_dir)
    out.mkdir(parents=True, exist_ok=True)
    _dump(out / "units.json", units)
    _dump(out / "floorplans.json", floorplans)
    _dump(out / "specials.json", specials)
    _dump(out / "leases.json", leases)
    _dump(out / "charges.json", charges_summary(leases))
    _write_csv(out / "units.csv", [{k: v for k, v in u.items() if k != "term_rents"} for u in units])
    _write_csv(out / "leases.csv", [{k: v for k, v in l.items() if k != "monthly_charges"} for l in leases])
    expected = int(cfg.prop.get("total_units") or 0)
    _dump(out / "meta.json", {
        "property_key": cfg.key, "entrata_property_id": pid, "as_of": day.isoformat(),
        "units_returned": len(units), "units_expected": expected,
        "unit_count_flag": bool(expected and len(units) != expected),
        "leases": len(leases), "specials_active": sum(1 for s in specials if s["active"]),
    })
    return out


def pull_rentcast(cfg: Config, client: RentCastClient | None = None, force: bool = False,
                  data_dir: Path = DATA_DIR, offline: bool = False) -> dict:
    """Fetch (or reuse cached) AVM per floor plan, nearby rental listings and zip market stats.

    Returns a summary of what came from cache vs. live, and any refusals.
    """
    rc_cfg = cfg.section("rentcast")
    client = client or RentCastClient(
        data_dir, monthly_limit=rc_cfg.get("monthly_limit", 50), reserve=rc_cfg.get("reserve", 10),
        ttl_days=rc_cfg.get("ttl_days"), offline=offline)
    prop = cfg.prop
    summary = {"live_calls": 0, "cached": 0, "stale": 0, "refused": []}

    def _track(fn, *a, **kw):
        try:
            r = fn(*a, force=force, **kw)
        except BudgetExceeded as e:
            summary["refused"].append(str(e))
            return None
        summary["live_calls" if not r["from_cache"] else ("stale" if r["stale"] else "cached")] += 1
        return r

    for params in _rentcast_requests(cfg).values():
        endpoint, p = params
        _track(client.get, endpoint, p)
    summary["calls_this_month"] = client.calls_this_month()
    summary["monthly_limit"] = client.monthly_limit
    return summary


def _rentcast_requests(cfg: Config) -> dict[str, tuple[str, dict]]:
    """The fixed set of RentCast requests for a property: one AVM per floor plan, listings, market."""
    rc = cfg.section("rentcast")
    prop = cfg.prop
    reqs: dict[str, tuple[str, dict]] = {}
    for name, fp in cfg.floorplans.items():
        reqs[f"avm:{name}"] = (RentCastClient.AVM, RentCastClient.avm_params(
            prop["address"], prop.get("rentcast_property_type", "Townhouse"),
            fp.bedrooms, fp.bathrooms, fp.sqft, rc.get("comp_count", 25)))
    reqs["listings"] = (RentCastClient.LISTINGS, RentCastClient.listings_params(
        prop["address"], rc.get("listing_radius_mi", 3.0),
        rc.get("listing_property_types", ["Townhouse", "Single Family"])))
    reqs["market"] = (RentCastClient.MARKETS, RentCastClient.market_params(prop["zip"]))
    return reqs


def load_rentcast(cfg: Config, data_dir: Path = DATA_DIR) -> dict:
    """Read whatever RentCast data is cached for this property, without calling the API."""
    client = RentCastClient(data_dir, offline=True)
    out: dict = {"avm": {}}
    for key, (endpoint, params) in _rentcast_requests(cfg).items():
        entry = client.cached(endpoint, params)
        if key.startswith("avm:"):
            out["avm"][key[4:]] = entry
        else:
            out[key] = entry
    return out


def leads_dir(cfg: Config, data_dir: Path = DATA_DIR) -> Path:
    return data_dir / "entrata_leads" / cfg.key


def pull_leads(cfg: Config, client: EntrataClient | None = None, day: date | None = None,
               data_dir: Path = DATA_DIR, months: int | None = None) -> dict:
    """Traffic history from Entrata getLeads, one cached file per calendar month.

    Closed months are fetched once; the current and previous month are refreshed every run.
    Only non-personal fields are written (see normalize_leads).
    """
    client = client or EntrataClient()
    day = day or date.today()
    months = months or int(cfg.section("traffic").get("history_months", 24))
    out = leads_dir(cfg, data_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "events").mkdir(exist_ok=True)
    fetched = 0
    y, m = day.year, day.month
    for i in range(months):
        last = min(date(y, m, calendar.monthrange(y, m)[1]), day)
        # Guest cards, then tours / appointments / walk-ins (lead funnel). Both PII-free.
        for path, fetch, norm in (
                (out / f"{y}-{m:02d}.json", client.leads, normalize_leads),
                (out / "events" / f"{y}-{m:02d}.json", client.lead_events, normalize_lead_events)):
            if i >= 2 and path.exists():
                continue
            _dump(path, norm(fetch(cfg.entrata_property_id, date(y, m, 1), last)))
            fetched += 1
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return {"files_fetched": fetched, "dir": str(out)}


def load_lead_events(cfg: Config, data_dir: Path = DATA_DIR) -> list[dict]:
    root = leads_dir(cfg, data_dir) / "events"
    rows: list[dict] = []
    if root.exists():
        for p in sorted(root.glob("*.json")):
            rows.extend(json.loads(p.read_text()))
    return rows


def load_leads(cfg: Config, data_dir: Path = DATA_DIR) -> list[dict]:
    root = leads_dir(cfg, data_dir)
    rows: list[dict] = []
    if root.exists():
        for p in sorted(root.glob("*.json")):
            rows.extend(json.loads(p.read_text()))
    return rows
