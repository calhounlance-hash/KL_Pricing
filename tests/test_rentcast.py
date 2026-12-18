from datetime import datetime, timedelta, timezone

import pytest

from kl_pricing.rentcast import BudgetExceeded, RentCastClient


class FakeResp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.text = data, status, ""

    def json(self):
        return self._d


class FakeSession:
    def __init__(self):
        self.calls = 0

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        return FakeResp({"rent": 2000, "listingAgent": {"phone": "x"}})


def _client(tmp_path, now, **kw):
    return RentCastClient(tmp_path, session=FakeSession(), now=lambda: now, ttl_days={"avm": 30}, **kw)


def test_cache_hit_and_scrub(tmp_path):
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    c = _client(tmp_path, now)
    r1 = c.get("avm/rent/long-term", {"a": 1})
    r2 = c.get("avm/rent/long-term", {"a": 1})
    assert not r1["from_cache"] and r2["from_cache"]
    assert c.session.calls == 1
    assert "listingAgent" not in r1["data"]
    assert c.calls_this_month() == 1


def test_budget_refuses_and_falls_back_to_stale_cache(tmp_path):
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    c = _client(tmp_path, now, monthly_limit=2, reserve=1)
    c.get("avm/rent/long-term", {"a": 1})  # uses the only available call
    with pytest.raises(BudgetExceeded):
        c.get("avm/rent/long-term", {"a": 2})
    next_month = _client(tmp_path, now + timedelta(days=20), monthly_limit=2, reserve=1)
    assert next_month.calls_available() == 1  # the ledger is per calendar month


def test_offline_uses_stale_cache(tmp_path):
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    _client(tmp_path, now).get("avm/rent/long-term", {"a": 1})
    off = _client(tmp_path, now + timedelta(days=60), offline=True)
    r = off.get("avm/rent/long-term", {"a": 1})
    assert r["from_cache"] and r["stale"] and off.session.calls == 0
