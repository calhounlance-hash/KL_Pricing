"""Write recommendation outputs: JSON, CSVs and a readable markdown summary."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from .config import DATA_DIR, Config


def _csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("")
        return
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def _money(x) -> str:
    return f"${x:,.0f}" if x is not None else "n/a"


def render_markdown(rec: dict) -> str:
    lines = [f"# {rec['property']} pricing recommendation, {rec['as_of']}", ""]
    lines.append(f"Stage: **{rec['stage'].replace('_', '-')}**, {rec['leased_units']} of {rec['total_units']} units "
                 f"leased ({rec['leased_share']:.0%}).")
    for s in rec["current_specials"]:
        lines.append(f"Active special: {s['header']}"
                     + (f" (~{s['weeks_free']:g} weeks free)" if s.get("weeks_free") else ""))
    lines += ["", "Effective rents assume a 12-month lease with the concession spread over the term.", "",
              "| Floor plan | Units (leased) | Market rent | Current base | Current weeks free | Current effective "
              "| Rec. base | Rec. weeks free | Rec. effective |",
              "|---|---|---|---|---|---|---|---|---|"]
    for p in rec["plans"]:
        lines.append(f"| {p.floorplan} | {p.units} ({p.leased_units}) | {_money(p.market.market_rent)} | "
                     f"{_money(p.current_base)} | {p.current_concession_weeks:g} | {_money(p.current_effective)} | "
                     f"{_money(p.recommended_base)} | {p.recommended_concession_weeks:g} | "
                     f"{_money(p.recommended_effective)} |")
    for p in rec["plans"]:
        lines += ["", f"## {p.floorplan}", ""]
        lines += [f"- {d}" for d in p.drivers]
        top = p.market.comps[:8]
        if top:
            lines += ["", "Top comps by weight:", "",
                      "| Address | Type | Beds | Sq ft | Built | Status | Days listed | Dist. mi | Rent | Adjusted |",
                      "|---|---|---|---|---|---|---|---|---|---|"]
            for a in top:
                c = a.comp
                lines.append(f"| {c.address} | {c.property_type} | {c.bedrooms} | {c.sqft or ''} | {c.year_built or ''} "
                             f"| {c.status} | {c.days_on_market if c.days_on_market is not None else ''} "
                             f"| {c.distance_mi if c.distance_mi is not None else ''} | {_money(c.rent)} "
                             f"| {_money(a.adjusted_rent)} |")
        grid = [g for g in p.term_grid if g["premium_pct"] or g["term_months"] == 12]
        if grid:
            lines += ["", "Lease terms priced away from base:", ""]
            lines += [f"- {g['term_months']} mo (ends {g['expires']}): {_money(g['rent'])}"
                      + (f" ({g['notes']})" if g["notes"] else "") for g in grid]
    lines += ["", "Data: Entrata (own data) and RentCast public listings and AVM. No nonpublic competitor data.", ""]
    return "\n".join(lines)


def write_outputs(cfg: Config, rec: dict, data_dir: Path = DATA_DIR) -> Path:
    out = data_dir / "recommendations" / cfg.key / rec["as_of"]
    out.mkdir(parents=True, exist_ok=True)
    plans = [p.row() for p in rec["plans"]]
    _csv(out / "floorplans.csv", plans)
    _csv(out / "units.csv", rec["units"])
    _csv(out / "term_grid.csv", [{"floorplan": p.floorplan, **g} for p in rec["plans"] for g in p.term_grid])
    _csv(out / "comps.csv", [{"floorplan": p.floorplan, **a.row()} for p in rec["plans"] for a in p.market.comps])
    # Comp-set summary for the pricing page: leveling of each comp-set plan to each subject plan.
    adj_rows = []
    for p in rec["plans"]:
        for a in p.market.comps:
            if a.comp.source != "survey":
                continue
            d = {k: a.adjustments.get(k, 0.0) for k in ("amenities_usd", "garage_usd", "fees_usd", "walk_usd")}
            unit = a.adjusted_rent - a.comp.rent - sum(d.values())
            pre_age = a.comp.rent
            for k in ("size", "bedrooms", "bathrooms", "loft"):
                pre_age *= 1 + a.adjustments.get(k, 0.0)
            age = pre_age * a.adjustments.get("age", 0.0)
            adj_rows.append({"subject_plan": p.floorplan, "comp_plan": a.comp.address, "comp_total": round(a.comp.rent),
                             "comp_special_weeks": a.comp.concession_weeks,
                             "special_source": ("assumed" if a.comp.concession_assumed else "public") if a.comp.concession_weeks else "",
                             "size_beds_baths": round(unit - age), "age": round(age), "amenities": round(d["amenities_usd"]), "garage": round(d["garage_usd"]),
                             "fees": round(d["fees_usd"]), "location_walk": round(d["walk_usd"]),
                             "total_adjustment": round(a.adjusted_rent - a.comp.rent), "leveled_rent": round(a.adjusted_rent),
                             "weight": round(a.weight, 2)})
    _csv(out / "comp_adjustments.csv", [{"id": i, **r} for i, r in enumerate(adj_rows)])
    summary = {k: v for k, v in rec.items() if k not in ("plans",)}
    summary["plans"] = [{**p.row(), "drivers": p.drivers, "signals": p.signals, "market": p.market.summary()}
                        for p in rec["plans"]]
    (out / "recommendation.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    (out / "README.md").write_text(render_markdown(rec))
    return out
