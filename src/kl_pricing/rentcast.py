"""RentCast client with a committed response cache and a monthly call budget.

RentCast's plan allows a small number of calls per month (50 on the current
plan), so every response is cached under ``data/rentcast/cache`` with a TTL per
endpoint, and every live call is counted in ``data/rentcast/usage.json``. A
call that would exceed ``monthly_limit - reserve`` is refused and the stale
cache is used instead. The API key is injected by the environment's proxy.

RentCast data is public listing and property-record data, which keeps the
module inside the "own data plus public or licensed data" rule. Listing agent
and office contact fields are dropped before anything is cached.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

BASE_URL = "https://api.rentcast.io/v1"
DROP_KEYS = {"listingAgent", "listingOffice", "builder", "owner", "history"}


class BudgetExceeded(RuntimeError):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _scrub(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items() if k not in DROP_KEYS}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


class RentCastClient:
    def __init__(self, data_dir: Path, monthly_limit: int = 50, reserve: int = 10,
                 ttl_days: dict[str, int] | None = None, offline: bool = False,
                 session: requests.Session | None = None, now=_utcnow):
        self.cache_dir = data_dir / "rentcast" / "cache"
        self.usage_path = data_dir / "rentcast" / "usage.json"
        self.monthly_limit = monthly_limit
        self.reserve = reserve
        self.ttl_days = ttl_days or {}
        self.offline = offline
        self.session = session or requests.Session()
        self.now = now

    # usage ledger -------------------------------------------------------------
    def _usage(self) -> dict:
        if self.usage_path.exists():
            return json.loads(self.usage_path.read_text())
        return {"months": {}, "log": []}

    def calls_this_month(self) -> int:
        return int(self._usage()["months"].get(self.now().strftime("%Y-%m"), 0))

    def calls_available(self) -> int:
        return max(0, self.monthly_limit - self.reserve - self.calls_this_month())

    def _record_call(self, endpoint: str, params: dict, status: int) -> None:
        u = self._usage()
        month = self.now().strftime("%Y-%m")
        u["months"][month] = int(u["months"].get(month, 0)) + 1
        u["log"].append({"at": self.now().isoformat(timespec="seconds"), "endpoint": endpoint,
                         "params": params, "status": status})
        self.usage_path.parent.mkdir(parents=True, exist_ok=True)
        self.usage_path.write_text(json.dumps(u, indent=2, sort_keys=True) + "\n")

    # cache --------------------------------------------------------------------
    @staticmethod
    def cache_key(endpoint: str, params: dict) -> str:
        blob = json.dumps({"e": endpoint, "p": params}, sort_keys=True)
        slug = endpoint.strip("/").replace("/", "_")
        return f"{slug}-{hashlib.sha1(blob.encode()).hexdigest()[:12]}.json"

    def _cache_path(self, endpoint: str, params: dict) -> Path:
        return self.cache_dir / self.cache_key(endpoint, params)

    def cached(self, endpoint: str, params: dict) -> dict | None:
        p = self._cache_path(endpoint, params)
        return json.loads(p.read_text()) if p.exists() else None

    def _fresh(self, entry: dict, endpoint: str) -> bool:
        ttl = self.ttl_days.get(endpoint.strip("/").split("/")[0], 7)
        fetched = datetime.fromisoformat(entry["fetched_at"])
        return self.now() - fetched < timedelta(days=ttl)

    # main entry ---------------------------------------------------------------
    def get(self, endpoint: str, params: dict, force: bool = False) -> dict:
        """Return {'fetched_at', 'endpoint', 'params', 'data', 'from_cache', 'stale'}."""
        entry = self.cached(endpoint, params)
        if entry and not force and self._fresh(entry, endpoint):
            return {**entry, "from_cache": True, "stale": False}
        if self.offline or self.calls_available() <= 0:
            if entry:
                return {**entry, "from_cache": True, "stale": True}
            why = "offline mode" if self.offline else (
                f"budget: {self.calls_this_month()} of {self.monthly_limit} calls used, reserve {self.reserve}")
            raise BudgetExceeded(f"No cached RentCast data for {endpoint} and no live call allowed ({why})")
        resp = self.session.get(f"{BASE_URL}/{endpoint.strip('/')}", params=params,
                                headers={"Accept": "application/json"}, timeout=60)
        self._record_call(endpoint, params, resp.status_code)
        if resp.status_code != 200:
            if entry:
                return {**entry, "from_cache": True, "stale": True, "error": f"HTTP {resp.status_code}"}
            raise RuntimeError(f"RentCast {endpoint}: HTTP {resp.status_code}: {resp.text[:300]}")
        entry = {"fetched_at": self.now().isoformat(timespec="seconds"), "endpoint": endpoint,
                 "params": params, "data": _scrub(resp.json())}
        p = self._cache_path(endpoint, params)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(entry, indent=1, sort_keys=True) + "\n")
        return {**entry, "from_cache": False, "stale": False}

    # typed helpers ------------------------------------------------------------
    @staticmethod
    def avm_params(address: str, property_type: str, bedrooms: float, bathrooms: float,
                   sqft: float, comp_count: int = 25) -> dict:
        return {"address": address, "propertyType": property_type, "bedrooms": bedrooms,
                "bathrooms": bathrooms, "squareFootage": int(sqft), "compCount": comp_count}

    @staticmethod
    def listings_params(address: str, radius_mi: float, property_types: list[str],
                        status: str = "Active", limit: int = 500) -> dict:
        return {"address": address, "radius": radius_mi, "propertyType": "|".join(property_types),
                "status": status, "limit": limit}

    @staticmethod
    def market_params(zip_code: str, history_months: int = 12) -> dict:
        return {"zipCode": zip_code, "dataType": "Rental", "historyRange": history_months}

    AVM, LISTINGS, MARKETS = "avm/rent/long-term", "listings/rental/long-term", "markets"
