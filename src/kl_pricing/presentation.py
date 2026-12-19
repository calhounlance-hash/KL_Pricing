"""How a price reads to a renter (LC 2026-12-19).

The model works out what a unit should rent for. This module decides the number
people actually see, because the same dollars read differently depending on the
digits:

1. **Left-digit thresholds.** A move that changes the leading digits ($999 to
   $1,009, $1,295 to $1,305) feels much bigger than the same dollars inside a
   band ($1,010 to $1,020). So:
   - an increase that would cross a hundred (or thousand) line by only a few
     dollars stops under the line instead, and crosses later, when the target
     clears it by enough to be worth the bigger perceived jump;
   - a cut that lands just above a line goes a few dollars further, to below it,
     when that costs little, because the new left digit is what people notice;
   - a move too small to notice that crosses no line is skipped (no churn).
2. **Endings.** $999 or $1,495 reads as a manufactured "sale" price and a round
   $1,000 as arbitrary; $978 reads as precise and intentional. Rents end in one
   of ``allowed_last_digits`` and never in ``avoid_endings``.
3. **Concessions** are shown the way they read largest at rent-sized amounts:
   whole months as "1 month free", otherwise dollars, rounded to a clean amount,
   and pushed up to a round threshold ($500, $1,000) when that is a small step.

Every number here comes from ``[presentation]`` in config/defaults.toml.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Presented:
    price: float
    note: str = ""          # empty when the presentation rules changed nothing worth saying
    raw: float | None = None


def _ok_ending(p: int, pc: dict) -> bool:
    if p % 10 not in pc["allowed_last_digits"]:
        return False
    return f"{p % 100:02d}" not in pc["avoid_endings"]


def nearest_allowed(x: float, pc: dict, direction: int = 0) -> int:
    """Closest price with an allowed ending. direction -1: at or below x, +1: at or above."""
    base = round(x)
    for k in range(0, 50):
        cands = []
        if direction <= 0:
            cands.append(base - k)
        if direction >= 0:
            cands.append(base + k)
        for c in cands:
            if c > 0 and _ok_ending(c, pc):
                if direction < 0 and c > x + 1e-9 or direction > 0 and c < x - 1e-9:
                    continue
                return c
    return base


def _step(t: int) -> str:
    return "thousand" if t % 1000 == 0 else "hundred"


def _clear_usd(t: int, pc: dict) -> float:
    return pc["thousand_clear_usd"] if t % 1000 == 0 else pc["hundred_clear_usd"]


def _crossed(lo: float, hi: float) -> list[int]:
    """Hundred lines T with lo < T <= hi."""
    first = math.floor(lo / 100) * 100 + 100
    return list(range(int(first), int(math.floor(hi)) + 1, 100))


def under_line(t: int, pc: dict) -> int:
    """The precise price just under a line, e.g. $988 under $1,000 (never $999)."""
    return nearest_allowed(t - pc["under_gap_usd"], pc, -1)


def present_rent(target: float | None, current: float | None, pc: dict, *, renewal: bool = False,
                 floor: float | None = None) -> Presented:
    """The rent to show for a model ``target`` given today's shown ``current`` rent.

    ``renewal``: a renewal can't be held under a line at or below the resident's current
    rent, so it crosses instead of being skipped. ``floor``: never show less than this.
    """
    if target is None:
        return Presented(price=None)
    if not pc.get("enabled", True):
        step = pc.get("fallback_rounding", 5)
        return Presented(price=round(target / step) * step if step else round(target, 2), raw=target)
    raw = target
    cand = nearest_allowed(target, pc)
    note = ""

    if current:
        move = cand - current
        lines = _crossed(min(current, cand), max(current, cand))
        if not lines and abs(move) < pc["min_move_usd"] and (floor is None or floor <= current):
            return Presented(price=current, raw=raw,
                             note=f"${abs(move):,.0f} change too small to notice; held at ${current:,.0f}")
        if move > 0 and lines:
            t = lines[-1]
            if cand - t < _clear_usd(t, pc):
                below = under_line(t, pc)
                if below > current:
                    cand, note = below, (f"held under ${t:,} (${raw:,.0f} would cross the {_step(t)} line by only "
                                         f"${raw - t:,.0f}; crosses once the target clears it by ${_clear_usd(t, pc):,.0f})")
                elif not renewal or floor is None or floor <= current:
                    # Crossing the line for a few dollars costs more in perception than it earns.
                    cand, note = current, (f"held at ${current:,.0f}: ${raw:,.0f} would cross ${t:,} by only "
                                           f"${raw - t:,.0f}")
        elif move < 0:
            # A cut reads by its new left digit: land under the next line down if it is close.
            t = math.floor(cand / 100) * 100
            if t > 0 and t < current and cand - t <= _reach(cand, pc):
                below = under_line(t, pc)
                extra = cand - below
                if extra <= _reach(cand, pc):
                    cand, note = below, (f"cut taken to ${below:,} (under ${t:,}) for ${extra:,.0f} more, since the "
                                         f"new {_step(t)} digit is what renters notice")
    else:
        t = math.floor(cand / 100) * 100
        if t > 0 and cand - t < pc["hundred_clear_usd"]:
            below = under_line(t, pc)
            if cand - below <= _reach(cand, pc):
                cand, note = below, f"priced under ${t:,} rather than just over it"

    if floor is not None and cand < floor:
        cand = current if current and abs(current - floor) < 0.5 else nearest_allowed(floor, pc, +1)
        note = (note + "; " if note else "") + f"held at the floor ${floor:,.0f}"
    if not note and abs(cand - round(raw)) >= 1 and pc.get("explain_endings", False):
        note = f"${raw:,.0f} shown as ${cand:,}"
    return Presented(price=float(cand), raw=raw, note=note)


def _reach(price: float, pc: dict) -> float:
    return min(pc["cut_reach_usd"], pc["cut_reach_pct"] * price)


def ending_flag(p: float | None, pc: dict) -> str:
    """Why a shown price reads badly, or '' when it is fine."""
    if not p:
        return ""
    p = int(round(p))
    if p % 100 in (99, 95, 98, 49) or p % 10 == 9:
        return "reads as a sale price"
    if p % 100 == 0 or p % 50 == 0:
        return "round number reads as arbitrary"
    return ""


# Concessions --------------------------------------------------------------------------------

def present_concession(weeks: float, base_rent: float | None, pc: dict) -> dict:
    """Show weeks free the way they read largest, with the true cost alongside."""
    if not weeks or not base_rent:
        return {"text": "", "usd": 0.0, "weeks": 0.0}
    usd = weeks * base_rent * 12 / 52
    months = weeks / (52 / 12)
    for m in (1, 2):
        if abs(months - m) <= pc["month_snap_weeks"] / (52 / 12):
            return {"text": f"{m} month{'s' if m > 1 else ''} free", "usd": round(base_rent * m, 2),
                    "weeks": round(weeks, 2), "note": f"{weeks:g} weeks is shown as {m} month{'s' if m > 1 else ''} free"}
    if months > 0.5 and abs(months - 0.5) <= 0.06:
        return {"text": "half a month free", "usd": round(base_rent / 2, 2), "weeks": round(weeks, 2), "note": ""}
    step = pc["concession_round_usd"]
    shown = max(step, round(usd / step) * step)
    note = ""
    for line in pc["concession_round_up_to"]:
        if shown < line <= usd * (1 + pc["concession_round_up_pct"]):
            note = f"${usd:,.0f} rounded up to ${line:,} off (reads much bigger for ${line - usd:,.0f} more)"
            shown = line
            break
    return {"text": f"${shown:,.0f} off", "usd": float(shown), "weeks": round(shown / (base_rent * 12 / 52), 2),
            "note": note}
