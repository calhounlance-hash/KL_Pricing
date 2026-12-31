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
        keys = list(dict.fromkeys(k for r in rows for k in r))
        w = csv.DictWriter(f, fieldnames=keys)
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
    lines += [f"- {x}" for x in (rec.get("special_check") or {}).get("flags", [])]
    lines += ["", "All rents are base rent, before required monthly fees. Effective rents assume a 12-month lease with "
              "the concession spread over the term.", "",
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
        if p.term_grid:
            lines += ["", "Lease terms by move-in date (base rent; * = term to promote):", "",
                      "| Move-in | " + " | ".join(f"{t} mo" for t in sorted({g['term_months'] for g in p.term_grid})) + " |",
                      "|---|" + "---|" * len({g['term_months'] for g in p.term_grid})]
            by_mi: dict = {}
            for g in p.term_grid:
                by_mi.setdefault(g["move_in"], []).append(g)
            for mi, gs in by_mi.items():
                lines.append(f"| {mi} | " + " | ".join(f"{_money(g['rent'])}{'*' if g['promote'] else ''}"
                                                       f" (ends {g['expires_month']})" for g in gs) + " |")
    fun = rec.get("funnel")
    if fun:
        b = fun["baseline"]
        lines += ["", "## Leasing funnel and lease pace", "",
                  f"Last {fun['recent_weeks']} weeks, by floor plan. Leads are Entrata guest cards (assigned to a plan by "
                  f"the plan or bedroom count asked for); tours are agent tours, walk-ins and booked self-guided tours; "
                  f"applications and signed leases are new leases only. Baseline: {b['source']} "
                  f"({b['weeks']:g} weeks before the window: lead-to-tour {b['lead_to_tour']:.0%}, tour-to-application "
                  f"{b['tour_to_app']:.0%}, application-to-lease {b['app_to_lease']:.0%}).", "",
                  "| Plan | Leads | Tours | Apps | Signed | Traffic vs normal | Lead-to-app (baseline) | App-to-lease (baseline) "
                  "| Pace /wk | Needed /wk | Pace move | Kept | Price move | Read |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for pl, f in fun["plans"].items():
            tr = f"{f['traffic_ratio']:.0%}" if f["traffic_ratio"] is not None else "new site"
            lines.append(f"| {pl} | {f['leads']:g} | {f['tours']:g} | {f['applications']:g} | {f['signed']:g} | {tr} "
                         f"| {f['lead_to_app']:.0%} ({f['baseline_lead_to_app']:.0%}) | {f['app_to_lease']:.0%} "
                         f"({f['baseline_app_to_lease']:.0%}) | {f['pace_per_week']:.2f} | {f['required_per_week']:.2f} "
                         f"| {f['raw_adj_pct']:+.1%} | {f['cut_share_kept']:.0%} | {f['adj_pct']:+.1%} | {f['diagnosis']} |")
        lines += ["", "Weekly funnel (whole property):", "",
                  "| Week of | Leads | Tours | Applications | Leases signed | Move-ins |", "|---|---|---|---|---|---|"]
        for w in fun["weekly"]:
            lines.append(f"| {w['week_of']}{' (partial)' if w['partial_week'] else ''} | {w['leads']} | {w['tours']} "
                         f"| {w['applications']} | {w['leases_signed']} | {w['move_ins']} |")
    ep = rec.get("expiration_profile") or []
    if ep:
        sea = rec["seasonality"]
        lines += ["", "## Lease expirations by month", "",
                  f"Share of {rec['total_units']} units whose lease ends in each month (signed + pending + "
                  f"projected lease-up + month-to-month spread) vs the cap. Seasonal demand index: "
                  f"{sea['own_weight']:.0%} own traffic ({sea['own_months']} months), rest US lease-start pattern.", "",
                  "| Month | Signed | Pending | Projected | Total | Share | Cap | Demand idx |", "|---|---|---|---|---|---|---|---|"]
        for r in ep:
            lines.append(f"| {r['month']} | {r['signed']:g} | {r['pending']:g} | {r['projected_leaseup']:g} | {r['total']:g} "
                         f"| {r['share']:.1%}{' over' if r['over_cap'] else ''} | {r['cap']:.0%} | {r['demand_index']:.2f} |")
    ren = rec.get("renewals") or []
    if ren:
        lines += ["", "## Renewal offers", "",
                  "| Unit | Plan | Lease end | Offer by | Current | Market | Rec. 12 mo | Increase | Retention | Promote | Notes |",
                  "|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in ren:
            lines.append(f"| {r['unit_number']} | {r['floorplan']} | {r['lease_end'] or 'MTM'} | {r['offer_by']} "
                         f"| {_money(r['current_rent'])} | {_money(r['market_rent'])} | {_money(r['rec_rent_12'])} "
                         f"| {r['rec_increase_pct']:+.1%} | {r['expected_retention']:.0%} | {r['promote_term']} mo | {r['notes']} |")
    lines += render_advertised(rec) + render_presentation(rec) + render_premiums(rec) + render_fees(rec)
    lines += ["", "Data: Entrata (own data) and RentCast public listings and AVM. No nonpublic competitor data.", ""]
    return "\n".join(lines)


def render_advertised(rec: dict) -> list[str]:
    lines = []
    if rec.get("loss_leaders"):
        lines += ["", "## Loss leaders and low-priced units", "",
                  "| Unit | Plan | Tagged in Entrata | Base rent | Plan rent today | Below plan | On website | Note |",
                  "|---|---|---|---|---|---|---|---|"]
        for r in rec["loss_leaders"]:
            lines.append(f"| {r['unit_number']} | {r['floorplan']} | {'yes' if r['tagged'] else 'no'} | {_money(r['base_rent'])} "
                         f"| {_money(r['plan_rent'])} | {r['discount_pct']:.0%} | {'yes' if r['on_website'] else 'no'} | {r['note']} |")
    if any(r["advertised_rent"] for r in rec.get("ad_check") or []):
        lines += ["", "## Advertised rents", "", "| Plan | Advertised | Lowest open unit, base | With fees | Today's rent used here | Check |",
                  "|---|---|---|---|---|---|"]
        for r in rec["ad_check"]:
            lines.append(f"| {r['floorplan']} | {_money(r['advertised_rent'])} | {_money(r['entrata_low_base'])} "
                         f"| {_money(r['entrata_low_total'])} | {_money(r['module_current_base'])} | {r['check']} |")
    return lines


def render_presentation(rec: dict) -> list[str]:
    lines = ["", "## How the prices read", "",
             "Rents end in precise digits ($978, not $999 or $1,000). Increases stop under a hundred line unless they clear "
             "it by enough to be worth the bigger-looking jump; cuts that land just above a line go under it. "
             "Concessions are shown the way they read largest.", "",
             "| Plan | Rec. base | Concession shown | Price note | Loss-leader option |", "|---|---|---|---|---|"]
    for p in rec["plans"]:
        cd = (p.signals.get("concession_display") or {})
        note = "; ".join(d.removeprefix("Price shown: ") for d in p.drivers if d.startswith("Price shown"))
        ll = p.signals.get("loss_leader") or {}
        llt = (f"Unit {ll['unit_number']} from {_money(ll['leader_rent'])}, rest {_money(ll['rest_of_plan_rent'])} "
               f"(leader ${ll['monthly_cost_leader']:,}/mo vs plan cut ${ll['monthly_cost_plan_cut']:,}/mo)"
               if ll.get("suggested") else f"no: {ll.get('reason', '')}")
        lines.append(f"| {p.floorplan} | {_money(p.recommended_base)} | {cd.get('text', '')} "
                     f"({p.recommended_concession_weeks:g} wks) | {note} | {llt} |")
    return lines


def render_premiums(rec: dict) -> list[str]:
    ap = rec.get("amenity_premiums") or {}
    if not ap:
        return []
    lines = ["", "## Unit amenity premiums", "",
             "| Premium | Status | $/mo | Units | Suggested | Evidence |", "|---|---|---|---|---|---|"]
    for r in ap.get("review", []):
        lines.append(f"| {r['label']} | {r['status']} | {r['amount']:+,.0f} | {r['units']} | {r['suggested']:+,} | {r['evidence']} |")
    sp = ap.get("implied_spread") or []
    if sp:
        lines += ["", f"{len(sp)} units ask more than the lowest rent in their plan, with no recorded reason "
                      "(premiums already in Entrata rents). The intake sheet asks the site team why.", ""]
    return lines


def render_fees(rec: dict) -> list[str]:
    f = rec.get("fees")
    if not f:
        return []
    s = f["subject"]
    lines = ["", "## Fees and other charges (viewed separately from rent)", "",
             f"Monthly fees, used in the weekly pricing: ours {_money(s['required_monthly'])} required "
             f"({_money(s['required_monthly_in_rent'])} already in the quoted rent); credited value of the services they buy "
             f"{_money(s['credited_value'])}/mo. One-time fees ({_money(s['required_one_time'])} required) are tracked only "
             f"and never enter pricing.", ""]
    if f.get("other_income_per_occupied_unit") is not None:
        lines.append(f"Billed beyond rent on current leases: {_money(f['other_income_per_occupied_unit'])} per occupied unit per month.")
    lines += ["", "Monthly fees (in weekly pricing):", "",
              "| Property | Required monthly | Utilities aside | Credited value | Itemized |", "|---|---|---|---|---|",
              f"| **Ours** | {_money(s['required_monthly'])} | {_money(s['required_monthly_ex_utilities'])} | "
              f"{_money(s['credited_value'])} | yes |"]
    for c in f["comps"]:
        lines.append(f"| {c['name']} | {_money(c['required_monthly'])} | {_money(c.get('required_monthly_ex_utilities'))} | "
                     f"{_money(c['credited_value'])} | {'yes' if c['itemized'] else 'no'} |")
    lines += ["", "One-time and optional fees (tracked only, not in pricing):", "",
              "| Property | Fee | Amount | Per | Required |", "|---|---|---|---|---|"]
    for l in f.get("one_time_lines", []) + [x for x in f.get("monthly_lines", []) if not x["required"]]:
        lines.append(f"| {'Ours' if l['property'] == 'subject' else l['property']} | {l['label']} | {_money(l['amount'])} "
                     f"| {l['per']} | {'yes' if l['required'] else 'optional'} |")
    if f["observed"]:
        lines += ["", "| Charge code (Entrata) | Leases | Share | Typical | Per occupied unit |", "|---|---|---|---|---|"]
        for r in f["observed"]:
            lines.append(f"| {r['charge_code']} | {r['leases']} | {r['share_of_leases']:.0%} | {_money(r['typical_amount'])} "
                         f"| {_money(r['per_occupied_unit'])} |")
    if f["flags"]:
        lines += [""] + [f"- {x}" for x in f["flags"]]
    return lines


def write_outputs(cfg: Config, rec: dict, data_dir: Path = DATA_DIR) -> Path:
    out = data_dir / "recommendations" / cfg.key / rec["as_of"]
    out.mkdir(parents=True, exist_ok=True)
    plans = [p.row() for p in rec["plans"]]
    _csv(out / "floorplans.csv", plans)
    _csv(out / "units.csv", rec["units"])
    _csv(out / "term_grid.csv", [{"floorplan": p.floorplan, **g} for p in rec["plans"] for g in p.term_grid])
    _csv(out / "expiration_profile.csv", rec.get("expiration_profile") or [])
    _csv(out / "renewals.csv", rec.get("renewals") or [])
    _csv(out / "leaseup_projection.csv", rec.get("leaseup_projection") or [])
    fun = rec.get("funnel") or {}
    _csv(out / "funnel.csv", [{"floorplan": k, **v} for k, v in (fun.get("plans") or {}).items()])
    _csv(out / "funnel_weekly.csv", fun.get("weekly") or [])
    _csv(out / "comps.csv", [{"floorplan": p.floorplan, **a.row()} for p in rec["plans"] for a in p.market.comps])
    # Comp-set summary for the pricing page: leveling of each comp-set plan to each subject plan.
    adj_rows = []
    for p in rec["plans"]:
        for a in p.market.comps:
            if a.comp.source != "survey":
                continue
            d = {k: a.adjustments.get(k, 0.0) for k in ("amenities_usd", "garage_usd", "fees_usd", "fee_value_usd", "walk_usd")}
            unit = a.adjusted_rent - a.comp.rent - sum(d.values())
            pre_age = a.comp.rent
            for k in ("size", "bedrooms", "bathrooms", "loft"):
                pre_age *= 1 + a.adjustments.get(k, 0.0)
            age = pre_age * a.adjustments.get("age", 0.0)
            adj_rows.append({"subject_plan": p.floorplan, "comp_plan": a.comp.address, "comp_total": round(a.comp.rent),
                             "comp_special_weeks": a.comp.concession_weeks,
                             "special_source": ("assumed" if a.comp.concession_assumed else "public") if a.comp.concession_weeks else "",
                             "size_beds_baths": round(unit - age), "age": round(age), "amenities": round(d["amenities_usd"]), "garage": round(d["garage_usd"]),
                             "monthly_fees": round(d["fees_usd"]), "fee_value": round(d["fee_value_usd"]), "location_walk": round(d["walk_usd"]),
                             "total_adjustment": round(a.adjusted_rent - a.comp.rent), "leveled_rent": round(a.adjusted_rent),
                             "weight": round(a.weight, 2)})
    _csv(out / "comp_adjustments.csv", [{"id": i, **r} for i, r in enumerate(adj_rows)])
    ap = rec.get("amenity_premiums") or {}
    _csv(out / "amenity_premiums.csv", ap.get("review") or [])
    _csv(out / "implied_premiums.csv", ap.get("implied_spread") or [])
    _csv(out / "amenity_intake.csv", ap.get("intake") or [])
    fees = rec.get("fees") or {}
    _csv(out / "fees.csv", fees.get("lines") or [])
    _csv(out / "fees_monthly.csv", fees.get("monthly_lines") or [])
    _csv(out / "fees_one_time.csv", fees.get("one_time_lines") or [])
    _csv(out / "fee_summary.csv", ([{"property": "subject", **fees["subject"]}] if fees else [])
         + [{"property": c["comp"], **c} for c in fees.get("comps", [])])
    _csv(out / "other_charges.csv", fees.get("observed") or [])
    _csv(out / "vacancy_by_month.csv", (rec.get("vacancy_cost") or {}).get("rows") or [])
    _csv(out / "loss_leader.csv", [{"floorplan": p.floorplan, **(p.signals.get("loss_leader") or {})} for p in rec["plans"]])
    _csv(out / "loss_leader_units.csv", rec.get("loss_leaders") or [])
    _csv(out / "ad_check.csv", rec.get("ad_check") or [])
    summary = {k: v for k, v in rec.items() if k not in ("plans",)}
    if ap:
        summary["amenity_premiums"] = {k: v for k, v in ap.items() if k != "intake"}
    summary["plans"] = [{**p.row(), "drivers": p.drivers, "signals": p.signals, "market": p.market.summary()}
                        for p in rec["plans"]]
    (out / "recommendation.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    (out / "README.md").write_text(render_markdown(rec))
    return out
