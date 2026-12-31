"""Comp selection and adjustment: a market rent per floor plan from public comps.

Inputs are RentCast AVM comparables and nearby rental listings (public listing
data only). Each comp's rent is adjusted to the subject floor plan for size,
bedrooms, loft, age and listing staleness, then weighted by distance, type,
status and similarity. The comp-derived rent is blended with the RentCast AVM.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime
from statistics import median

from .config import Config, FloorPlan


@dataclass
class Comp:
    id: str
    address: str
    property_type: str
    status: str             # Active | Inactive (off market, likely leased)
    bedrooms: float | None
    bathrooms: float | None
    sqft: float | None
    rent: float
    year_built: int | None
    days_on_market: int | None
    removed_date: str | None
    distance_mi: float | None
    correlation: float | None
    source: str             # avm | listing | survey
    features: dict | None = None    # tracked comps: amenities, garage, walkability (see comp_sets)
    comp_key: str | None = None
    base_rent: float | None = None  # survey: base rent before fees and concession
    fees: float = 0.0               # required monthly fees included in ``rent``
    concession_weeks: float = 0.0
    concession_assumed: bool = False  # special not public; assumed from other comps
    fee_value: float = 0.0          # credited value of the services its required fees buy (fees.py)
    fee_value_basis: str = ""       # itemized | assumed


ADJUSTMENT_KEYS = ("size", "bedrooms", "bathrooms", "loft", "age", "stale", "amenities_usd", "garage_usd", "walk_usd", "fees_usd", "fee_value_usd")


@dataclass
class AdjustedComp:
    comp: Comp
    adjusted_rent: float
    weight: float
    adjustments: dict[str, float]

    def row(self) -> dict:
        d = asdict(self.comp)
        d["features"] = ";".join(f"{k}={v}" for k, v in sorted((d.get("features") or {}).items()))
        d.update(adjusted_rent=round(self.adjusted_rent, 2), weight=round(self.weight, 4),
                 **{f"adj_{k}": round(self.adjustments.get(k, 0.0), 4) for k in ADJUSTMENT_KEYS})
        return d


def haversine_mi(lat1, lon1, lat2, lon2) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _comp_from(raw: dict, source: str, subject_ll: tuple[float, float] | None) -> Comp | None:
    rent = raw.get("price")
    if not rent:
        return None
    dist = raw.get("distance")
    if dist is None and subject_ll and raw.get("latitude") is not None:
        dist = haversine_mi(subject_ll[0], subject_ll[1], raw["latitude"], raw["longitude"])
    return Comp(
        id=raw.get("id") or raw.get("formattedAddress"),
        address=raw.get("formattedAddress") or "",
        property_type=raw.get("propertyType") or "",
        status=raw.get("status") or "",
        bedrooms=raw.get("bedrooms"),
        bathrooms=raw.get("bathrooms"),
        sqft=raw.get("squareFootage"),
        rent=float(rent),
        year_built=raw.get("yearBuilt"),
        days_on_market=raw.get("daysOnMarket"),
        removed_date=raw.get("removedDate"),
        distance_mi=round(dist, 3) if dist is not None else None,
        correlation=raw.get("correlation"),
        source=source,
    )


def _dedupe_key(c: Comp) -> tuple:
    street = c.address.split(",")[0].strip().lower()
    return (street, c.bedrooms, c.sqft, c.rent)


def collect_comps(rentcast: dict) -> tuple[list[Comp], tuple[float, float] | None]:
    """Union of AVM comparables (all floor plans) and listings.

    De-duplicated by RentCast id, then by street line + beds + sq ft + rent, which
    catches the same home listed twice ("9024 Foggy Brooks Loop" and "..., Unit 1").
    """
    subject_ll = None
    by_id: dict[str, Comp] = {}
    for entry in (rentcast.get("avm") or {}).values():
        if not entry:
            continue
        d = entry["data"]
        if subject_ll is None and d.get("latitude") is not None:
            subject_ll = (d["latitude"], d["longitude"])
        for raw in d.get("comparables", []):
            c = _comp_from(raw, "avm", subject_ll)
            if c and c.id not in by_id:
                by_id[c.id] = c
    listings = (rentcast.get("listings") or {}).get("data") or []
    for raw in listings:
        c = _comp_from(raw, "listing", subject_ll)
        if c and c.id not in by_id:
            by_id[c.id] = c
    seen: set = set()
    out = []
    for c in by_id.values():
        k = _dedupe_key(c)
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out, subject_ll


def _parse_day(s: str | None) -> date | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date()


def feature_adjustment(c: Comp, subject: dict | None, adj: dict) -> float:
    """$ adjustment for amenities, garage, walkability and fees: value x (subject has - comp has).

    ``subject`` carries the subject's features, the [adjustments] values (under
    "_values") and the subject's required monthly fees. Comps without a feature
    profile (RentCast homes) are assumed to have no community amenities; garage
    and walkability unknown on either side count as equal.
    """
    if not subject:
        return 0.0
    vals = subject["_values"]
    feats = c.features or {}
    amen = 0.0
    for k in AMENITY_KEYS:
        if k in vals:
            amen += vals[k] * (int(bool(subject.get(k))) - int(bool(feats.get(k))))
    garage = 0.0
    if "garage_cars" in subject and "garage_cars" in feats:
        gv = {int(k): v for k, v in vals.get("garage_value", {}).items()}
        top = max(gv) if gv else 0
        g = lambda n: gv.get(min(int(n), top), 0)
        garage = g(subject["garage_cars"]) - g(feats["garage_cars"])
    walk = 0.0
    if "pedestrian_score" in subject and "pedestrian_score" in feats:
        walk = vals.get("pedestrian_per_point", 0) * (subject["pedestrian_score"] - feats["pedestrian_score"])
    loc = 0.0
    if feats.get("location_adj_pct"):
        loc = -c.rent * feats["location_adj_pct"]
    # Monthly fees only (LC 2026-12-19): one-time fees never enter pricing. Kept as two separate
    # lines: what the fees cost (our monthly fees come off) and what the services they buy are worth.
    sf = subject.get("_fees")
    fee_value = 0.0
    if sf:
        fees = -sf["outside_rent"]
        fee_value = sf["value"] - (c.fee_value or 0.0)
    else:
        fees = -float(subject.get("required_monthly_fees", 0) or 0)
    if "_fee_total" in subject:   # Entrata gave base rent: take off every required fee so market rent is a base rent
        fees = -subject["_fee_total"]
    adj["amenities_usd"], adj["garage_usd"], adj["walk_usd"], adj["fees_usd"] = amen, garage, walk + loc, fees
    adj["fee_value_usd"] = fee_value
    return amen + garage + walk + loc + fees + fee_value


AMENITY_KEYS = ("pool", "clubhouse", "fitness", "dog_park", "outdoor_kitchen", "controlled_access",
                "coworking", "private_yard", "smart_home", "washer_dryer", "townhome", "utilities_included")


def adjust_comp(c: Comp, fp: FloorPlan, cc: dict, today: date, subject: dict | None = None) -> AdjustedComp | None:
    adj: dict[str, float] = {}
    rent = c.rent
    # size, bedrooms and bathrooms: % (elasticity) or $ per unit, per cc["unit_adjust_method"]
    usd = cc.get("unit_adjust_method", "pct") == "usd"
    if c.sqft:
        if usd:
            d = cc["usd_per_sqft"] * (fp.sqft - c.sqft)
            adj["size"] = d / rent
            rent += d
        else:
            factor = (fp.sqft / c.sqft) ** cc["size_elasticity"]
            adj["size"] = factor - 1
            rent *= factor
    if c.bedrooms is not None and c.bedrooms != fp.bedrooms:
        if usd:
            d = cc["bed_adjust_usd"] * (fp.bedrooms - c.bedrooms)
            adj["bedrooms"] = d / rent
            rent += d
        else:
            f = 1 + cc["bed_adjust_pct"] * (fp.bedrooms - c.bedrooms)
            adj["bedrooms"] = f - 1
            rent *= f
    if c.bathrooms is not None and c.bathrooms != fp.bathrooms:  # half bath counts 0.5
        if usd:
            d = cc["bath_adjust_usd"] * (fp.bathrooms - c.bathrooms)
            adj["bathrooms"] = d / rent
            rent += d
        else:
            f = 1 + cc["bath_adjust_pct"] * (fp.bathrooms - c.bathrooms)
            adj["bathrooms"] = f - 1
            rent *= f
    if fp.loft:
        adj["loft"] = cc["loft_premium_pct"]
        rent *= 1 + cc["loft_premium_pct"]
    # Age: comps older than the reference year are adjusted up. For an older subject, set
    # age_reference_year to its build year and age_adjust_both_ways so newer comps come down.
    ref_year = cc.get("age_reference_year") or cc["new_construction_year"]
    if c.year_built and (c.year_built < ref_year or (cc.get("age_adjust_both_ways") and c.year_built > ref_year)):
        f = 1 + cc["age_adjust_pct_per_decade"] * (ref_year - c.year_built) / 10
        adj["age"] = f - 1
        rent *= f
    if c.source != "survey" and c.status == "Active" and (c.days_on_market or 0) > cc["stale_listing_days"]:
        adj["stale"] = -cc["stale_listing_haircut_pct"]
        rent *= 1 - cc["stale_listing_haircut_pct"]

    rent += feature_adjustment(c, subject, adj)

    w = cc["type_weights"].get(c.property_type, 0.0)
    w *= cc["active_weight"] if c.status == "Active" else cc["leased_weight"]
    if c.distance_mi is not None:
        w *= math.exp(-c.distance_mi / cc["distance_decay_mi"])
    if c.sqft:
        w *= max(0.2, 1 - abs(fp.sqft - c.sqft) / fp.sqft / cc["sqft_tolerance"] * 0.5)
    else:
        w *= 0.5
    if c.bedrooms is not None and c.bedrooms != fp.bedrooms:
        w *= 0.5
    if w <= 0:
        return None
    return AdjustedComp(c, rent, w, adj)


def _eligible(c: Comp, fp: FloorPlan, cc: dict, today: date, bed_tol: int) -> bool:
    if c.property_type not in cc["type_weights"] or cc["type_weights"][c.property_type] <= 0:
        return False
    if c.bedrooms is None or abs(c.bedrooms - fp.bedrooms) > bed_tol:
        return False
    if c.source != "survey" and c.distance_mi is not None and c.distance_mi > cc["max_distance_mi"]:
        return False
    if c.sqft and abs(c.sqft - fp.sqft) / fp.sqft > cc["sqft_tolerance"]:
        return False
    if c.status != "Active":
        removed = _parse_day(c.removed_date)
        if removed and (today - removed).days > cc["leased_lookback_days"]:
            return False
    return True


def weighted_median(values: list[float], weights: list[float]) -> float:
    pairs = sorted(zip(values, weights))
    total = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= total / 2:
            return v
    return pairs[-1][0]


@dataclass
class MarketRent:
    floorplan: str
    comp_rent: float | None
    avm_rent: float | None
    market_rent: float | None
    comps_used: int
    widened: bool
    comps: list[AdjustedComp]
    survey_rent: float | None = None
    survey_comps: int = 0
    compset_share: float = 0.0

    def summary(self) -> dict:
        rents = [a.adjusted_rent for a in self.comps]
        return {
            "floorplan": self.floorplan,
            "comp_rent": round(self.comp_rent, 2) if self.comp_rent else None,
            "avm_rent": self.avm_rent,
            "market_rent": round(self.market_rent, 2) if self.market_rent else None,
            "comps_used": self.comps_used,
            "widened_to_adjacent_bedrooms": self.widened,
            "compset_rent": round(self.survey_rent, 2) if self.survey_rent else None,
            "compset_comps": self.survey_comps, "compset_share": self.compset_share,
            "adjusted_rent_p25": round(_pct(rents, 0.25), 2) if rents else None,
            "adjusted_rent_p75": round(_pct(rents, 0.75), 2) if rents else None,
        }


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def market_rent_for(fp: FloorPlan, comps: list[Comp], avm_entry: dict | None, cfg: Config,
                    today: date, subject: dict | None = None) -> MarketRent:
    cc = dict(cfg.section("comps"))
    cs = cfg.section("compset")
    has_survey = any(c.source == "survey" for c in comps)
    if has_survey:
        cc["type_weights"] = {**{k: v * cs.get("rentcast_weight_with_compset", 1.0) for k, v in cc["type_weights"].items()},
                              "Survey": cs.get("survey_weight", 3.0)}
        cc["sqft_tolerance"] = max(cc["sqft_tolerance"], cs.get("max_sqft_gap", 0.3))
    widened = False
    chosen = [c for c in comps if _eligible(c, fp, cc, today, bed_tol=0)]
    if len(chosen) < cc["min_comps"]:
        widened = True
        chosen = [c for c in comps if _eligible(c, fp, cc, today, bed_tol=1)]
    adjusted = [a for c in chosen if (a := adjust_comp(c, fp, cc, today, subject))]
    survey = [a for a in adjusted if a.comp.source == "survey"]
    public = [a for a in adjusted if a.comp.source != "survey"]
    if public:
        mid = median(a.adjusted_rent for a in public)
        band = cc["outlier_band_pct"]
        public = [a for a in public if abs(a.adjusted_rent / mid - 1) <= band]
    rc_rent = weighted_median([a.adjusted_rent for a in public], [a.weight for a in public]) if public else None
    avm_rent = (avm_entry or {}).get("data", {}).get("rent") if avm_entry else None
    if avm_rent and subject:   # the AVM stands in for our quoted rent, which includes these fees
        avm_rent -= subject.get("_fees_in_rent", 0.0)
    if rc_rent and avm_rent:
        dev = cc["avm_max_deviation_pct"]
        avm_used = min(max(avm_rent, rc_rent * (1 - dev)), rc_rent * (1 + dev))
        rc_market = (1 - cc["avm_weight"]) * rc_rent + cc["avm_weight"] * avm_used
    else:
        rc_market = rc_rent or avm_rent
    # Tracked comp set (public website survey), leveled to the subject: weighted mean, no outlier trim.
    survey_rent = None
    if survey:
        tw = sum(a.weight for a in survey)
        survey_rent = sum(a.adjusted_rent * a.weight for a in survey) / tw
    share = cs.get("compset_share", 0.7) if len(survey) >= cs.get("min_survey_comps", 2) else 0.0
    if survey_rent and rc_market and share:
        market = share * survey_rent + (1 - share) * rc_market
    else:
        market = rc_market or survey_rent
        if survey_rent and not rc_market:
            share = 1.0   # no RentCast data for this property: the comp set alone sets market
    comp_rent = rc_rent
    adjusted = survey + public
    return MarketRent(fp.name, comp_rent, avm_rent, market, len(adjusted), widened,
                      sorted(adjusted, key=lambda a: (a.comp.source != "survey", -a.weight)),
                      survey_rent=survey_rent, survey_comps=len(survey), compset_share=share)
