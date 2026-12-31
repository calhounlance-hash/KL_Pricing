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
| `src/kl_pricing/specials.py` | Reads posted specials: weeks free, term, end date, limits, and flags. |
| `src/kl_pricing/advertised.py` | Loss-leader tags from Entrata, low-priced units, and the advertised-price check. |
| `src/kl_pricing/recommend.py` | Baseline recommender: market rent, demand and days-on-market adjustments, base vs. concession levers, lease-term grid. |
| `data/entrata/<property>/<date>/` | Sanitized daily snapshots (units, floor plans, leases, specials). |
| `data/rentcast/` | Cached RentCast responses and `usage.json` call ledger. |
| `data/recommendations/<property>/<date>/` | Output: `README.md` summary, floor plan, unit, term-grid and comp CSVs. |

## Rent presentation, unit premiums, loss leaders and fees (LC 2026-12-19)

- **How a price reads** (`presentation.py`, `[presentation]`). Rents end in precise digits ($978, not $999 or
  $1,000). An increase that would cross a hundred line by only a few dollars ($999 to $1,009) stops under it and
  crosses once the target clears the line; a cut that lands just above a line goes under it when that is cheap;
  moves too small to notice are skipped. Applies to new-lease base rents, the term grid and renewals. Concessions
  show as "1 month free" or a rounded dollar amount, pushed up to a round line ($1,000 off) when that is close.
- **Unit amenity premiums** (`amenities.py`, `config/unit_amenities/<key>.toml`, `[amenity_premiums]`). Request
  (an intake sheet of every unit, `amenity_intake.csv`), establish (premiums start `proposed`, only `approved`
  ones change prices), track (dated history in the registry, `amenity_premiums.csv` each run) and adjust
  (premium vs plain units of the same plan: lease-up share leased, stabilized days on market).
  `implied_premiums.csv` lists Entrata asking rents that already differ inside a plan. A plan can override
  `garage_cars` (Alverton's Whitley is 1-car).
- **Loss leader** (`leader.py`, `[loss_leader]`). Suggests one unit per plan at a sharp "from" price, keeping
  the rest at full rent, only when the plan is short on traffic (prospects convert normally) and has 3+
  vacancies. Never when people tour and don't apply, or applications stall. The least desirable unit leads.
  A unit is an actual loss leader while Entrata carries a "Loss Leader" amenity on it (`advertised.py`,
  `entrata_amenity_names`). Tagged units never set the plan's rent, keep their own price, and stop a second
  leader from being suggested. A low price without the tag is flagged in `loss_leader_units.csv`, never assumed.
- **Base rent and fees.** Entrata's quoted rent can include required monthly fees; its base rent is kept apart.
  Every current and recommended rent is base rent. Comps are compared on total monthly cost, then our required
  fees come off once. `required_fees_in_rent`, `current_total` and `recommended_total` show the total.
- **Specials** (`specials.py`). Reads weeks free, the lease term a special needs, its end date and "select units"
  or "up to" limits. A dated special stops counting after its date; text that can't be read is flagged, never
  silently zero. The posted special is compared with concessions on new leases from the last 90 days.
- **Ad check** (`ad_check.csv`). Put advertised prices in `data/ad_checks/<key>/<date>.csv` (`floorplan`,
  `advertised_rent`, `advertised_fees`, `source`); each run compares them with the lowest open unit in Entrata and
  today's rent here. The folder is gitignored because it holds rents.
- **Fees** (`fees.py`, `config/fees/<key>.toml`, `[comps.<id>.fees]`, `[fees]`). Our fee schedule and each
  comp's, what each costs and what it is worth to the renter, viewed separately from rent. Only required monthly
  fees enter the weekly pricing; one-time fees (application, admin, pet fees) are tracked, never priced. Leveling credits required services (usage
  utilities in full, other services at `value_share` of their value). Entrata scheduled charges show what
  residents pay beyond rent (`other_charges.csv`). Flags: fees that buy nothing, required fees not advertised,
  fees well above comps, billed charges missing from the schedule.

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
