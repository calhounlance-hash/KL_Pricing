# KL Pricing

Yield management and dynamic pricing for build-to-rent (BTR), scattered single-family (SFR) and
multifamily rentals. Pilot property: **Alverton Townhomes** (Charlotte 28216, Entrata property 100176428, 60 units).

**Data rule:** only our own data (Entrata) plus public or licensed data (RentCast listings, AVM and
market stats). No nonpublic competitor data is pooled or used.

## Layout

| Path | What |
|---|---|
| `config/defaults.toml` | Every model parameter, with comments. Placeholders until base parameters are set. |
| `config/<property>.toml` | Property facts and overrides (address, unit count, floor plans). |
| `src/kl_pricing/entrata.py` | Read-only Entrata client; normalizers strip resident PII before anything is written. |
| `src/kl_pricing/rentcast.py` | RentCast client with a committed cache, per-endpoint TTLs and a monthly call budget. |
| `src/kl_pricing/pull.py` | Nightly-ready pull: Entrata every run, RentCast only when its cache expires. |
| `config/comp_sets/<property>.toml` | Tracked comp set: each comp's status (active / watch / drop), website, and features (amenities, garage, walkability, location). |
| `data/comp_surveys/<property>/<date>.csv` | Rents, fees, specials and availability captured from each comp's **public** website. |
| `src/kl_pricing/compset.py` | Loads the comp set and latest survey; normalizes quoted prices to total monthly effective cost. |
| `src/kl_pricing/comps.py` | Comp selection, adjustment (size, bedrooms, loft, age, stale listings) and weighting. |
| `src/kl_pricing/recommend.py` | Baseline recommender: market rent, demand and days-on-market adjustments, base vs. concession levers, lease-term grid. |
| `data/entrata/<property>/<date>/` | Sanitized daily snapshots (units, floor plans, leases, specials). |
| `data/rentcast/` | Cached RentCast responses and `usage.json` call ledger. |
| `data/recommendations/<property>/<date>/` | Output: `README.md` summary, floor plan, unit, term-grid and comp CSVs. |

## Usage

```bash
pip install -e .[dev]
kl-pricing pull alverton          # Entrata snapshot + RentCast refresh if cache expired and budget allows
kl-pricing recommend alverton     # price from latest snapshot and cached comps (no API calls)
kl-pricing nightly alverton       # both
kl-pricing nightly alverton --offline-rentcast   # never call RentCast
pytest
```

API keys are never in code: the cloud environment's proxy injects them for `apis.entrata.com` and
`api.rentcast.io`. Run on the environment that has those secrets.

## How the baseline recommender works

1. **Market rent per floor plan.** RentCast AVM comparables plus active rental listings within
   `listing_radius_mi`, filtered by bedrooms, distance and size. Each comp is adjusted to the floor plan
   (size elasticity, bedroom delta, loft, age, stale-listing haircut), weighted by type, status (recently
   leased beats asking), distance and similarity, trimmed for outliers, and the weighted median is
   blended with the RentCast AVM (clipped to stay near the comps).
   **Tracked comp set.** Every BTR/MFR property gets a comp set. CoStar or other licensed data is used only to
   find comps and their physical facts; rents, fees, specials and availability come only from each comp's own
   public site, logged in a dated survey. Comps without public rents are `watch` or `drop`, not priced.
   Survey comps are **leveled** to the subject: size and bedrooms (%), then a $ value per amenity, garage
   space, walkability point and location (`[adjustments]` in `config/defaults.toml`), and fees (compared on
   total monthly cost, then the subject's own required fees are taken off). Market rent is
   `compset_share` x leveled comp-set rent + the rest x the RentCast-derived rent.
   Comp rents are effective (public special spread over 12 months). A blank `concession_weeks` in the survey
   means no special is posted; if other active comps post one, the median public special is assumed for it
   (`assume_concession_when_unposted`), and the summary marks it "assumed".
2. **Construction / rehab.** While a site is under construction (auto-detected from Entrata delivery dates) or in
   rehab, it is priced below the leveled market (`[construction]`): about -5% with nothing delivered, easing to -1%
   at the last delivery and 0 after a punch-list period. Lease-up plus construction discounts are capped together.
   Units in `adjacent_buildings` get extra weeks free.
2. **Target effective rent** = market x (1 + positioning premium) x (1 + demand) x (1 + days on market),
   kept inside a floor/ceiling band around market and within one run's step of today's effective rent.
   - **Lease pace and funnel** (`src/kl_pricing/funnel.py`, `[funnel]`). Per plan, signed new leases plus live
     applications (weighted by the site's own application-to-lease rate) per week over the last 6 weeks, against
     the pace needed: lease-up = units left to reach 90% within `leaseup_plan.target_months` of the first lease;
     stabilized = exposed units over the budget vacancy plus move-outs not yet on notice, over 60 days (never
     below normal turnover). Price move = `pace_sensitivity` x ln(pace / needed), capped. The funnel (Entrata
     guest cards, tours from getLeadEvents, applications, leases) then decides how much of a cut to take: a
     plan converting normally but short on traffic, or whose applications stall before signing, keeps only
     `traffic_limited_share` of the cut (LC's dead-market rule); poor lead-to-application conversion takes it
     all. Lease-ups use this in place of the old pace rule; stabilized sites add it to forward exposure
     (vacant + notice, net of pre-leased), capped together at `combined_max_pct`. Outputs `funnel.csv` and
     `funnel_weekly.csv`. Traffic data is PII-free and stays in gitignored `data/entrata_leads/`.
   - Days on market uses each ready unit's available date.
3. **Two levers.** Base (face) rent and concession (weeks free) are recommended separately.
   `concession_first` holds face rent and solves for weeks free, burning concessions off before raising
   base; `base_first` moves base first. Base moves are capped per run.
4. **Seasonality.** A demand index by month (US lease-start shape, blended with the property's own Entrata
   guest-card history once it has 12+ months) nudges new-lease rent for move-ins in the next 45 days
   (`[seasonality]`).
5. **Lease terms and expirations** (`src/kl_pricing/expirations.py`, `[expirations]`). Each offered term
   (9/12/15/18/24) is priced off the 12-month rent for move-ins now, +30 and +60 days: the move-out cost at
   the end of the term (make-ready, leasing, vacant days for that season) spread over the term; a premium when
   the term ends in a month over its seasonal cap (LC: spring 8%, summer 12%, fall 6%, winter 3% of units) and
   a small discount when it ends in a month with room; a lock-in charge on terms past 12 months for the
   renewal increase given up (`market_growth_pct`; optional month-13 step-up, off by default); and a premium
   for holding a ready unit for a later move-in. The cheapest term is flagged "promote". In a lease-up,
   unleased units are projected to lease from their Entrata delivery dates at the target pace, so the
   first-year expiration wave counts against the caps before it is signed (`[leaseup_plan]`).
6. **Renewals** (`src/kl_pricing/renewals.py`, `[renewals]`). Leases ending within 150 days get an offer, due
   `offer_lead_days` before the end. The increase maximizes expected revenue (renew vs. turnover and re-lease
   at our new-lease rent), within never-reduce / minimum increase, max % and $, and a cap on rent plus other
   charges together, and honors a budgeted retention goal. Each offer comes with the same term grid and a
   month-to-month rate.

Traffic history (Entrata getLeads, names and contacts stripped) is cached per month in `data/entrata_leads/`
(gitignored).

Nightly scheduling is documented in `docs/nightly.md` but is **not** set up.
