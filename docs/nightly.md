# Running nightly (not scheduled yet)

The pull is built to run once a night, but no schedule exists until the owner says go.

What a nightly run does:

1. `kl-pricing nightly alverton`
2. Entrata: 5 to 7 read-only calls (units, floor plans/pricing, specials, leases by status group). Fast and unmetered.
3. RentCast: only requests whose cache has expired, and only while `usage.json` shows calls left
   under `monthly_limit - reserve`. With default TTLs (AVM 30 days, listings 7 days, market 30 days)
   that is about 8 calls a month for one property. Otherwise it reuses the cache and notes it is stale.
4. Writes `data/entrata/<key>/<date>/` and `data/recommendations/<key>/<date>/`, then commits them.

Options when ready: a Claude Code scheduled task on the environment that has the Entrata and RentCast
secrets, or a GitHub Actions cron if the keys are added as repository secrets (the code would then need
to send the headers itself, since the proxy would not be there).
