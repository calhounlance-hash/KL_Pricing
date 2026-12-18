"""Static web page of the latest recommendation per property, for GitHub Pages (docs/)."""
from __future__ import annotations

import csv
import html
import json
from pathlib import Path

from .config import DATA_DIR, REPO_ROOT

CSS = """
:root{color-scheme:light dark;--bg:light-dark(#fff,#0d1416);--ink:light-dark(#14161a,#e8ecec);--mut:light-dark(#5b636b,#9aa5a8);
--line:light-dark(#e3e6e8,#243034);--acc:#0b5d63;--acc2:light-dark(#0b5d63,#4fb3b9);--panel:light-dark(#f6f8f8,#131d20)}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,system-ui,sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 18px 60px}h1{font:400 clamp(30px,5vw,46px)/1.08 "Libre Caslon Text",Georgia,serif;margin:0 0 10px}
h2{font-size:20px;margin:36px 0 10px}p.lede{font-size:18px;max-width:70ch}.mut{color:var(--mut);font-size:14px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin:22px 0}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:16px}.kpi b{display:block;font:400 34px/1.1 "Libre Caslon Text",Georgia,serif}
.plan{margin:14px 0}.row{display:grid;grid-template-columns:10em minmax(0,1fr) 5.5em;gap:8px;align-items:center;font-size:14px}
.track{height:14px}.fill{height:100%;border-radius:3px}.v{text-align:right;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--mut);font-weight:600}td.n,th.n{text-align:right}
.drivers{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px}
.card ul{margin:6px 0 0;padding-left:1.1em;font-size:14px}footer{margin-top:40px}
"""


def _m(v) -> str:
    try:
        return f"${float(v):,.0f}"
    except (TypeError, ValueError):
        return ""


def _e(v) -> str:
    return html.escape("" if v is None else str(v))


def _table(headers: list[tuple[str, bool]], rows: list[list[str]]) -> str:
    th = "".join(f'<th class="{"n" if n else ""}">{_e(h)}</th>' for h, n in headers)
    body = "".join("<tr>" + "".join(f'<td class="{"n" if headers[i][1] else ""}">{c}</td>' for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def render(key: str, rec_dir: Path, comp_set: dict) -> str:
    r = json.loads((rec_dir / "recommendation.json").read_text())
    plans = r["plans"]
    units = sum(p["units"] for p in plans)
    w = lambda k: sum(p["units"] * (p[k] or 0) for p in plans) / units
    mkt = sum(p["units"] * (p["market"]["market_rent"] or 0) for p in plans) / units
    gap = 1 - w("current_effective") / mkt
    weeks = sorted({p["recommended_concession_weeks"] for p in plans})
    mx = max(max(p["market"]["market_rent"] or 0, p["current_effective"] or 0, p["recommended_effective"] or 0) for p in plans) * 1.05
    bars = ""
    for p in plans:
        bars += f'<div class="plan"><b>{_e(p["floorplan"])}</b> <span class="mut">· {p["units"]} units, {p["leased_units"]} leased</span>'
        for lab, val, col in (("Effective today", p["current_effective"], "#9aa5a8"), ("Recommended", p["recommended_effective"], "var(--acc2)"),
                              ("Leveled market", p["market"]["market_rent"], "#ff7a1a")):
            bars += (f'<div class="row"><span>{lab}</span><div class="track"><div class="fill" style="width:{(val or 0) / mx * 100:.1f}%;'
                     f'background:{col}"></div></div><span class="v">{_m(val)}</span></div>')
        bars += "</div>"
    plan_rows = [[_e(p["floorplan"]), str(p["units"]), str(p["leased_units"]), _m(p["market"].get("compset_rent")), _m(p["market"]["comp_rent"]),
                  _m(p["market"]["market_rent"]), f'{p["signals"].get("occupancy_position_pct", 0):+.1%}', _m(p["signals"].get("model_target_effective") or p["target_effective"]),
                  _m(p["current_base"]), f'{p["current_concession_weeks"]:g}', _m(p["current_effective"]),
                  f'<b>{_m(p["recommended_base"])}</b>', f'<b>{p["recommended_concession_weeks"]:g}</b>', f'<b>{_m(p["recommended_effective"])}</b>'] for p in plans]
    drivers = "".join(f'<div class="card"><b>{_e(p["floorplan"])}</b><ul>' + "".join(f"<li>{_e(d.replace('->', '→'))}</li>" for d in p["drivers"]) + "</ul></div>" for p in plans)
    order = {"active": 0, "watch": 1, "drop": 2}
    cs_rows = [[_e(v.get("name", k)), _e(v.get("status", "").capitalize()), _e(v.get("units", "")), _e(v.get("year_built", "")), _e(v.get("notes", ""))]
               for k, v in sorted(comp_set.items(), key=lambda kv: order.get(kv[1].get("status"), 3))]
    comps = list(csv.DictReader((rec_dir / "comps.csv").open()))
    seen: dict = {}
    comp_rows = []
    for c in comps:
        seen[c["floorplan"]] = seen.get(c["floorplan"], 0) + 1
        if seen[c["floorplan"]] > 8:
            continue
        f = lambda k: float(c.get(k) or 0)
        usd = lambda k: "" if not f(k) else f'{"+" if f(k) > 0 else "−"}${abs(f(k)):,.0f}'
        comp_rows.append([_e(c["floorplan"]), "Comp set" if c["source"] == "survey" else "RentCast",
                          _e(c["address"].replace(", Charlotte, NC 28216", "")), _e(c["bedrooms"]), _e(c["sqft"]), _m(c["rent"]),
                          f'{f("adj_size") + f("adj_bedrooms") + f("adj_bathrooms"):+.1%}', usd("adj_amenities_usd"), usd("adj_garage_usd"),
                          usd("adj_fees_usd"), _m(c["adjusted_rent"])])
    unit_rows = [[_e(u["unit_number"]), _e(u["floorplan"]), _e(u["status"]), _e(u["available_date"]), _e(u["days_on_market"]),
                  _m(u["current_rent"]), _m(u["recommended_base"]), _e(u["recommended_concession_weeks"])]
                 for u in csv.DictReader((rec_dir / "units.csv").open())]
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(r["property"])} pricing recommendation</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=Libre+Caslon+Text&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><main>
<h1>{_e(r["property"])}: pricing recommendation</h1>
<p class="lede">As of {_e(r["as_of"])}, {r["leased_units"]} of {r["total_units"]} units leased ({_e(r["stage"].replace("_", "-"))}).
Effective rents sit {gap:.0%} below the leveled comp market. Recommendation: hold base rent and set the concession to {" – ".join(f"{x:g}" for x in weeks)} weeks free.</p>
<p class="mut">Effective rent = base rent with weeks free spread over a 12-month lease. Market rent = 70% tracked comp set (rents from each comp's public website, leveled to the subject) + 30% public RentCast homes. CoStar is used only to identify comps.</p>
<div class="kpis"><div class="kpi"><span class="mut">Leveled market rent</span><b>{_m(mkt)}</b></div>
<div class="kpi"><span class="mut">Effective rent today</span><b>{_m(w("current_effective"))}</b></div>
<div class="kpi"><span class="mut">Recommended effective</span><b>{_m(w("recommended_effective"))}</b></div></div>
<h2>Each plan moves toward its leveled market</h2>{bars}
<h2>Recommendation by floor plan</h2>
{_table([("Plan", False), ("Units", True), ("Leased", True), ("Comp set", True), ("RentCast", True), ("Market", True), ("Lease-up position", True), ("Model target", True),
         ("Base today", True), ("Weeks free today", True), ("Effective today", True), ("Rec. base", True), ("Rec. weeks free", True), ("Rec. effective", True)], plan_rows)}
<p class="mut">Each refresh moves effective rent at most 5%, so the recommendation closes part of the gap to the model target.</p>
<h2>Why, plan by plan</h2><div class="drivers">{drivers}</div>
<h2>Tracked comp set</h2>{_table([("Comp", False), ("Status", False), ("Units", True), ("Built", True), ("Notes", False)], cs_rows)}
<h2>How comps are leveled</h2>
<p class="mut">Rent is the comp's total monthly cost after any public special. Size/beds/baths is a % adjustment; amenities, garage (2-car $200, 1-car $95) and fees are $ adjustments.</p>
{_table([("For plan", False), ("Source", False), ("Comp", False), ("Beds", True), ("Sq ft", True), ("Rent", True), ("Size/beds/baths", True),
         ("Amenities", True), ("Garage", True), ("Fees", True), ("Leveled", True)], comp_rows)}
<h2>Unleased units</h2>
{_table([("Unit", False), ("Plan", False), ("Status", False), ("Available", False), ("Days on market", True), ("Rent today", True), ("Rec. base", True), ("Rec. weeks free", True)], unit_rows)}
<footer class="mut">Generated by KL Pricing from Entrata, public comp websites and RentCast on {_e(r["as_of"])}. Parameters other than garage values are placeholders; not yet backtested.</footer>
</main></body></html>"""


def build_site(keys: list[str], data_dir: Path = DATA_DIR, out_dir: Path | None = None) -> Path:
    from .compset import load_comp_set
    out_dir = out_dir or REPO_ROOT / "docs" / "site"
    out_dir.mkdir(parents=True, exist_ok=True)
    links = []
    for key in keys:
        root = data_dir / "recommendations" / key
        latest = sorted(p for p in root.iterdir() if p.is_dir())[-1]
        (out_dir / f"{key}.html").write_text(render(key, latest, load_comp_set(key)))
        links.append(f'<li><a href="{key}.html">{_e(key.title())}</a> <span class="mut">({_e(latest.name)})</span></li>')
    (out_dir / "index.html").write_text(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>KL Pricing</title><style>{CSS}</style></head><body><main><h1>KL Pricing</h1><p class="lede">Latest pricing recommendation by property.</p>
<ul>{"".join(links)}</ul></main></body></html>""")
    (out_dir / ".nojekyll").write_text("")
    return out_dir
